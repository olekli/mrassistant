//! Deliberately small JSON Schema dialect. No references, pattern engines,
//! default filling or type coercion. Validate before and after generation.
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeSet;

#[derive(Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum Output {
    Text {},
    JsonSchema { schema: Value },
}

impl Output {
    pub fn format(&self) -> &'static str {
        match self {
            Self::Text {} => "text",
            Self::JsonSchema { .. } => "json_schema",
        }
    }

    pub fn valid(&self) -> bool {
        match self {
            Self::Text {} => true,
            Self::JsonSchema { schema } => {
                schema["type"] == "object"
                    && schema.to_string().len() <= 32768
                    && shape(schema, 0, &mut 256)
            }
        }
    }

    pub fn decode(&self, content: &str) -> Option<Value> {
        if content.trim().is_empty() || content.len() > 262144 {
            return None;
        }
        match self {
            Self::Text {} => Some(Value::String(content.to_owned())),
            Self::JsonSchema { schema } => {
                let value = serde_json::from_str(content).ok()?;
                matches_schema(schema, &value).then_some(value)
            }
        }
    }
}

fn kind(node: &Value) -> Option<(&str, bool)> {
    match node.get("type")? {
        Value::String(s) => Some((s, false)),
        Value::Array(types) if types.len() == 2 && types[1] == "null" => {
            Some((types[0].as_str()?, true))
        }
        _ => None,
    }
}

fn shape(node: &Value, depth: u8, budget: &mut usize) -> bool {
    if depth > 12 || *budget == 0 {
        return false;
    }
    *budget -= 1;
    let Some((ty, _)) = kind(node) else {
        return false;
    };
    let fields = node.as_object().unwrap().len();
    match ty {
        "object" => {
            let (Some(properties), Some(required)) =
                (node["properties"].as_object(), node["required"].as_array())
            else {
                return false;
            };
            fields == 4
                && node["additionalProperties"] == false
                && (1..=64).contains(&properties.len())
                && properties.len() == required.len()
                && properties.iter().all(|(name, child)| {
                    !name.is_empty()
                        && name.len() <= 96
                        && !name.chars().any(char::is_control)
                        && required.iter().any(|key| key == name)
                        && shape(child, depth + 1, budget)
                })
        }
        "array" => fields == 2 && shape(&node["items"], depth + 1, budget),
        "string" if fields == 2 => node["enum"].as_array().is_some_and(|v| {
            (1..=256).contains(&v.len())
                && v.iter().all(|s| s.as_str().is_some_and(|s| s.len() <= 256))
                && v.iter()
                    .filter_map(Value::as_str)
                    .collect::<BTreeSet<_>>()
                    .len()
                    == v.len()
        }),
        "string" | "number" | "integer" | "boolean" => fields == 1,
        _ => false,
    }
}

fn matches_schema(node: &Value, value: &Value) -> bool {
    let Some((ty, nullable)) = kind(node) else {
        return false;
    };
    if value.is_null() {
        return nullable;
    }
    match ty {
        "object" => value.as_object().is_some_and(|obj| {
            let props = node["properties"].as_object().unwrap();
            obj.len() == props.len()
                && props
                    .iter()
                    .all(|(key, child)| obj.get(key).is_some_and(|v| matches_schema(child, v)))
        }),
        "array" => value.as_array().is_some_and(|items| {
            items.len() <= 1024 && items.iter().all(|v| matches_schema(&node["items"], v))
        }),
        "string" => value.is_string() && node["enum"].as_array().is_none_or(|v| v.contains(value)),
        "integer" => value.is_i64() || value.is_u64(),
        "number" => value.is_number(),
        "boolean" => value.is_boolean(),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn output(child: Value) -> Output {
        Output::JsonSchema {
            schema: json!({"type":"object","properties":{"answer":child},"additionalProperties":false,"required":["answer"]}),
        }
    }

    #[test]
    fn bounded_structured_output() {
        for child in [
            json!({"$ref":"file:///bad"}),
            json!({"type":"string","format":"url"}),
            json!({"type":"object","required":[],"properties":{"answer":{"type":"string"}},"additionalProperties":false}),
            json!({"type":["integer","number"]}),
            json!({"type":"string","enum":["a","a"]}),
        ] {
            assert!(!output(child).valid());
        }
        let mut deep = json!({"type":"string"});
        for _ in 0..15 {
            deep = json!({"type":"array","items":deep});
        }
        assert!(!output(deep).valid());
        let schema =
            output(json!({"type":"array","items":{"type":["string","null"],"enum":["a","b"]}}));
        assert!(schema.valid());
        assert!(schema.decode(r#"{"answer":["a",null]}"#).is_some());
        for v in [
            r#"{"answer":["z"]}"#,
            r#"{"answer":[],"extra":2}"#,
            r#"{"answer":null}"#,
            "{}",
            "null",
        ] {
            assert!(schema.decode(v).is_none());
        }
    }
}
