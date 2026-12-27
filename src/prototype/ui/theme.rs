//! Graphite+ uses neutral surfaces. Color identifies focus, labels and content.
use super::*;
use std::sync::LazyLock;

// Keep the RGB definition beside its nearest portable xterm-256 equivalent.
// The first 16 ANSI colors can be remapped by the user's terminal profile.
macro_rules! palette {
    ($($name:ident = $hex:literal, $index:literal;)*) => {
        $(pub(super) const $name: Color = Color::from_u32($hex);)*

        fn indexed(color: Color) -> Color {
            match color {
                $($name => Color::Indexed($index),)*
                other => other,
            }
        }
    };
}

palette! {
    PAPER = 0x000000, 16;
    INK = 0xcccac5, 252;
    QUIET = 0xaba9a4, 248;
    NAV = 0x161616, 234;
    SOFT = 0x232323, 235;
    DIVIDER = 0x333333, 236;
    RULE = 0x696967, 242;
    STRIP = 0x3a3a38, 237;
    SHORTCUT = 0xe7e5df, 254;
    FOCUS = 0x50504f, 239;
    MARK = 0xf1eee8, 255;
    TAB = 0x383836, 238;
    KEY = 0x99d5ff, 117;
    LABEL = 0xc4b8ea, 183;
    WHEN = 0xe7c487, 222;
    REQUEST = 0x91d7c2, 115;
    ERROR = 0xff9c91, 210;
}

/// Fill unpainted cells too. Leaving the background reset would show the
/// terminal profile's background through empty parts of a pane.
pub(super) fn finish(frame: &mut Frame, monochrome: bool) {
    for cell in &mut frame.buffer_mut().content {
        if monochrome {
            // Preserve reverse, bold and underline even with NO_COLOR.
            cell.fg = Color::Reset;
            cell.bg = Color::Reset;
        } else {
            if cell.fg == Color::Reset {
                cell.fg = INK;
            }
            if cell.bg == Color::Reset {
                cell.bg = PAPER;
            }
        }
    }
}

/// Convert at the terminal boundary, after laying out text and selections.
pub(super) fn terminal_colors(frame: &mut Frame) {
    static RGB: LazyLock<bool> = LazyLock::new(|| {
        matches!(
            std::env::var("COLORTERM").as_deref(),
            Ok("truecolor" | "24bit")
        ) || std::env::var("TERM").is_ok_and(|s| s.ends_with("-direct"))
    });
    if !*RGB {
        for cell in &mut frame.buffer_mut().content {
            cell.fg = indexed(cell.fg);
            cell.bg = indexed(cell.bg);
        }
    }
}

pub(super) fn strip() -> Style {
    Style::new().fg(SHORTCUT).bg(STRIP)
}

/// Each hint starts with its key. A multi-key prefix belongs to the key too.
pub(super) fn hints(text: &str) -> Line<'static> {
    let mut line = Line::default();
    for (i, hint) in text.split("   ").enumerate() {
        if i > 0 {
            line.push_span("   ");
        }
        let start = hint.strip_prefix("Ctrl-w ").map_or(0, |_| 7);
        let split = hint[start..].find(' ').map_or(hint.len(), |n| start + n);
        line.push_span(hint[..split].to_owned().fg(KEY).bold());
        line.push_span(hint[split..].to_owned());
    }
    line
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn terminal_fallbacks_preserve_black_and_distinguish_selections() {
        assert_eq!(indexed(PAPER), Color::Indexed(16));
        assert_ne!(indexed(FOCUS), indexed(SOFT));
        assert_ne!(indexed(STRIP), indexed(DIVIDER));
        assert_eq!(indexed(Color::Reset), Color::Reset);
        assert_eq!(
            hints("Ctrl-w g Go to   ? More").to_string(),
            "Ctrl-w g Go to   ? More"
        );
    }
}
