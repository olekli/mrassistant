//! Graphite+ inline accents for untrusted mail, notes and task text.
use super::theme::{ERROR, KEY, LABEL, QUIET, REQUEST, WHEN};
use ratatui::{
    style::{Style, Stylize},
    text::{Line, Span},
};
use regex::Regex;
use std::sync::LazyLock;
use unicode_segmentation::GraphemeCursor;

// Both readers use the same bounded list. No regular expressions or commands
// are accepted from the environment, even if a keyword contains punctuation.
pub(super) fn keywords() -> &'static [String] {
    static KEYWORDS: LazyLock<Vec<String>> = LazyLock::new(|| {
        parse_keywords(&std::env::var("MRASSISTANT_KEYWORDS").unwrap_or_default())
    });
    &KEYWORDS
}

fn parse_keywords(value: &str) -> Vec<String> {
    let mut terms: Vec<_> = value
        .split(',')
        .filter(|s| super::clean(s) == *s)
        .map(str::trim)
        .filter(|s| !s.is_empty() && s.len() <= 80)
        .take(32)
        .map(str::to_owned)
        .collect();
    terms.sort_by_key(|s| std::cmp::Reverse(s.len()));
    terms
}

// Match whole words and phrases without consuming the surrounding punctuation.
// URLs and addresses win over dates, keywords and task numbers inside them.
fn pattern(terms: &[String]) -> Regex {
    let literals = terms
        .iter()
        .map(|t| regex::escape(t))
        .collect::<Vec<_>>()
        .join("|");
    let custom = if literals.is_empty() {
        String::new()
    } else {
        format!("(?<custom>(?-x:{literals})) |")
    };
    let rules = r#"(?ix)
        (?<marker> \[[1-9][0-9]{0,2}\] ) |
        \b{start-half} (?:
            (?<link> (?:https?://|ftp://|file:|news:|www\.) [^\s<>"']* [^\s<>"'.,;:!?)}\]] ) |
            (?<reference> [a-z0-9._+-]+ @ [a-z0-9._-]* [a-z0-9_] | [a-z]{2,12}-[0-9]+ ) |
            CUSTOM
            (?<alert> overdue | past\s+due | überfällig ) |
            (?<time>
                (?:[01]?[0-9]|2[0-3]):[0-5][0-9] (?:\s*(?:Uhr|am|pm))? |
                [0-9]{4}-[0-9]{2}-[0-9]{2} | [0-9]{1,2}\.[0-9]{1,2}\. (?:[0-9]{2,4})? |
                [0-9]{1,2} (?:st|nd|rd|th|\.)? \s+
                    (?:Jan(?:uary|uar)?|Feb(?:ruary|ruar)?|Mar(?:ch)?|März|Apr(?:il)?|May|Mai|
                       Jun(?:e|i)?|Jul(?:y|i)?|Aug(?:ust)?|Sep(?:tember)?|O[ck]t(?:ober)?|
                       Nov(?:ember)?|De[cz](?:ember)?) |
                today|tomorrow|yesterday|heute|morgen|gestern|
                Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|
                Montag|Dienstag|Mittwoch|Donnerstag|Freitag|Samstag|Sonntag|
                deadline|due\s+date|Abgabefrist|Frist|fällig|spätestens
            ) |
            (?<request>
                (?:please\s+)?(?:confirm|approve|review|reply|respond) |
                bitte\s+(?:bestätigen|prüfen|antworten|freigeben)|Rückmeldung|Bescheid
            ) |
            (?<bold> \*[a-z0-9*-]+\* ) | _[a-z0-9_-]+_
        ) \b{end-half}
    "#;
    Regex::new(&rules.replace("CUSTOM", &custom)).expect("valid inline highlight rules")
}

static PATTERN: LazyLock<Regex> = LazyLock::new(|| pattern(keywords()));

pub(super) fn highlight(text: &str) -> Vec<Span<'static>> {
    inline(super::clean(text), &PATTERN)
}

pub(super) fn lines(body: &str) -> Vec<Line<'static>> {
    let mut signature = false;
    body.lines()
        .map(|raw| {
            let text = super::clean(raw);
            let mut rest = text.trim_start();
            let mut depth = 0;
            while let Some(quoted) = rest.strip_prefix('>') {
                depth += 1;
                rest = quoted.trim_start();
            }
            // A quoted signature separator belongs to the quoted message.
            signature |= text.trim_end() == "--";
            let line = Line::from(inline(text, &PATTERN));
            if depth > 0 {
                line.fg(if depth % 2 == 1 { QUIET } else { LABEL })
            } else if signature {
                line.fg(QUIET)
            } else {
                line
            }
        })
        .collect()
}

fn inline(text: String, rules: &Regex) -> Vec<Span<'static>> {
    let mut spans = Vec::new();
    let mut plain = 0;
    for hit in rules.captures_iter(&text) {
        let word = hit.get(0).unwrap();
        // Splitting the middle of an emoji or combining sequence into spans
        // changes its terminal width. Leave partial grapheme matches untouched.
        let boundary = |at| {
            GraphemeCursor::new(at, text.len(), true)
                .is_boundary(&text, 0)
                .unwrap_or(false)
        };
        if !boundary(word.start()) || !boundary(word.end()) {
            continue;
        }
        let style = if hit.name("time").is_some() {
            Style::new().fg(WHEN).bold()
        } else if hit.name("request").is_some() {
            Style::new().fg(REQUEST).bold()
        } else if hit.name("alert").is_some() {
            Style::new().fg(ERROR).bold()
        } else if hit.name("reference").is_some() || hit.name("marker").is_some() {
            Style::new().fg(KEY)
        } else if hit.name("custom").is_some() {
            Style::new().fg(KEY).bold().underlined()
        } else if hit.name("link").is_some() {
            Style::new().fg(KEY).underlined()
        } else if hit.name("bold").is_some() {
            Style::new().fg(REQUEST).bold()
        } else {
            Style::new().fg(REQUEST).underlined()
        };
        if plain < word.start() {
            spans.push(Span::raw(text[plain..word.start()].to_owned()));
        }
        spans.push(Span::styled(word.as_str().to_owned(), style));
        plain = word.end();
    }
    if spans.is_empty() {
        return vec![Span::raw(text)];
    }
    if plain < text.len() {
        spans.push(Span::raw(text[plain..].to_owned()));
    }
    spans
}

#[cfg(test)]
mod tests {
    use super::*;
    use ratatui::style::{Color, Modifier};
    use unicode_width::UnicodeWidthStr;

    fn accents(spans: &[Span<'_>]) -> Vec<(String, Color)> {
        spans
            .iter()
            .filter_map(|s| Some((s.content.to_string(), s.style.fg?)))
            .collect()
    }

    #[test]
    fn quotes_cycle_and_only_unquoted_separators_start_signatures() {
        let body = lines("> -- \n > > reply\n>>>>> deep\nplain\n-- \nName");
        assert_eq!(body[0].style.fg, Some(QUIET));
        assert_eq!(body[1].style.fg, Some(LABEL));
        assert_eq!(body[2].style.fg, Some(QUIET));
        assert_eq!(body[3].style.fg, None);
        assert_eq!(body[4].style.fg, Some(QUIET));
        assert_eq!(body[5].style.fg, Some(QUIET));
    }

    #[test]
    fn isolate_links_and_emphasis_without_losing_punctuation_or_spacing() {
        let text = "Mira  <m+1@oak.example>  (https://oak.example/ü?a=1), *ship* _today_.";
        let body = lines(text);
        assert_eq!(body[0].to_string(), text);
        assert_eq!(
            accents(&body[0].spans),
            [
                ("m+1@oak.example".into(), KEY),
                ("https://oak.example/ü?a=1".into(), KEY),
                ("*ship*".into(), REQUEST),
                ("_today_".into(), REQUEST),
            ]
        );
    }

    #[test]
    fn keep_empty_lines_and_sanitize_controls_before_highlighting() {
        let body = lines("Hello\r\n\r\n\x1b[2J\u{202e}www.example.org");
        assert_eq!(body.len(), 3);
        assert_eq!(body[1].to_string(), "");
        assert_eq!(body[2].to_string(), " [2J www.example.org");
        assert_eq!(body[2].spans.last().unwrap().style.fg, Some(KEY));
        assert_eq!(
            Line::from(highlight("A\x07B\u{2067}C")).to_string(),
            "A B C"
        );
    }

    #[test]
    fn highlight_whole_phrases_and_references_in_both_languages() {
        let text = "Bitte prüfen: Abgabefrist Montag, 21.12., um 12:00 Uhr. Bitte bestätigen bis 4. März. Please confirm Friday at 11:00, PILOT-72 (overdue) · 2026-12-19. Überfällig! Fristverlängerung preview yesterdays";
        let spans = inline(text.to_owned(), &pattern(&[]));
        assert_eq!(
            accents(&spans),
            [
                ("Bitte prüfen".into(), REQUEST),
                ("Abgabefrist".into(), WHEN),
                ("Montag".into(), WHEN),
                ("21.12.".into(), WHEN),
                ("12:00 Uhr".into(), WHEN),
                ("Bitte bestätigen".into(), REQUEST),
                ("4. März".into(), WHEN),
                ("Please confirm".into(), REQUEST),
                ("Friday".into(), WHEN),
                ("11:00".into(), WHEN),
                ("PILOT-72".into(), KEY),
                ("overdue".into(), ERROR),
                ("2026-12-19".into(), WHEN),
                ("Überfällig".into(), ERROR),
            ]
        );
        assert_eq!(Line::from(spans).to_string(), text);
    }

    #[test]
    fn custom_keywords_are_bounded_literals_and_do_not_split_graphemes() {
        let terms = parse_keywords("  tee, Tee trinken, .* , (, A+B, 👩, #3, \x1b[0m, a\u{202e}b");
        assert_eq!(terms.len(), 7);
        let text = "TEe Trinken, Teekanne, A+B, AaB, #3 👩🏾‍🔧 https://oak.example/tee.";
        let spans = inline(text.to_owned(), &pattern(&terms));
        assert_eq!(
            accents(&spans),
            [
                ("TEe Trinken".into(), KEY),
                ("A+B".into(), KEY),
                ("#3".into(), KEY),
                ("https://oak.example/tee".into(), KEY),
            ]
        );
        assert!(spans[0].style.add_modifier.contains(Modifier::UNDERLINED));
        let line = Line::from(spans);
        assert_eq!(line.width(), text.width());
        assert_eq!(line.to_string(), text);
        assert_eq!(parse_keywords(&"a,".repeat(60)).len(), 32);
        assert!(parse_keywords(&"ä".repeat(41)).is_empty());
    }
}
