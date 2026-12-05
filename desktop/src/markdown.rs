use crate::MdBlock;

fn parse_numbered(line: &str) -> Option<(&str, &str)> {
    let dot = line.find(". ")?;
    if dot == 0 || dot > 4 {
        return None;
    }
    let num = &line[..dot];
    if num.bytes().all(|b| b.is_ascii_digit()) {
        Some((num, line[dot + 2..].trim()))
    } else {
        None
    }
}

/// Clean noisy inline markdown syntax (`**bold**`, `[label](url)`) outside backtick code spans
/// so plain Slint Text renders calm, readable prose.
fn clean_inline(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let chars: Vec<char> = s.chars().collect();
    let n = chars.len();
    let mut i = 0;
    let mut in_tick = false;

    while i < n {
        if chars[i] == '`' {
            in_tick = !in_tick;
            out.push('`');
            i += 1;
            continue;
        }
        if !in_tick {
            if i + 1 < n && ((chars[i] == '*' && chars[i + 1] == '*') || (chars[i] == '_' && chars[i + 1] == '_')) {
                let marker = chars[i];
                let mut j = i + 2;
                let mut found = None;
                while j + 1 < n {
                    if chars[j] == '`' {
                        break;
                    }
                    if chars[j] == marker && chars[j + 1] == marker {
                        found = Some(j);
                        break;
                    }
                    j += 1;
                }
                if let Some(end) = found {
                    if end > i + 2 {
                        for k in (i + 2)..end {
                            out.push(chars[k]);
                        }
                        i = end + 2;
                        continue;
                    }
                }
            }
            if chars[i] == '[' {
                if let Some(rel_close) = chars[i + 1..].iter().position(|&c| c == ']') {
                    let close_br = i + 1 + rel_close;
                    if close_br + 1 < n && chars[close_br + 1] == '(' {
                        if let Some(rel_paren) = chars[close_br + 2..].iter().position(|&c| c == ')') {
                            let close_p = close_br + 2 + rel_paren;
                            let label: String = chars[i + 1..close_br].iter().collect();
                            let url: String = chars[close_br + 2..close_p].iter().collect();
                            out.push_str(&label);
                            if !url.is_empty() && url != label {
                                out.push_str(" (");
                                out.push_str(&url);
                                out.push(')');
                            }
                            i = close_p + 1;
                            continue;
                        }
                    }
                }
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

pub fn parse_markdown_blocks(src: &str, copied_block: Option<usize>) -> Vec<MdBlock> {
    let mut blocks = Vec::new();
    let mut in_code = false;
    let mut code_lang = String::new();
    let mut code_lines: Vec<String> = Vec::new();
    let mut para: Vec<String> = Vec::new();

    let flush_para = |para: &mut Vec<String>, blocks: &mut Vec<MdBlock>| {
        if !para.is_empty() {
            blocks.push(MdBlock {
                kind: "p".into(),
                text: clean_inline(&para.join("\n")).into(),
                lang: Default::default(),
                prefix: Default::default(),
                copied: false,
            });
            para.clear();
        }
    };

    for raw in src.lines() {
        let trimmed = raw.trim_start();
        if let Some(rest) = trimmed.strip_prefix("```") {
            if in_code {
                let idx = blocks.len();
                blocks.push(MdBlock {
                    kind: "code".into(),
                    text: code_lines.join("\n").into(),
                    lang: std::mem::take(&mut code_lang).into(),
                    prefix: Default::default(),
                    copied: copied_block == Some(idx),
                });
                code_lines.clear();
                in_code = false;
            } else {
                flush_para(&mut para, &mut blocks);
                in_code = true;
                code_lang = rest.trim().to_string();
            }
            continue;
        }
        if in_code {
            code_lines.push(raw.to_string());
            continue;
        }
        if trimmed.is_empty() {
            flush_para(&mut para, &mut blocks);
            continue;
        }
        if trimmed == "---" || trimmed == "***" || trimmed == "___" {
            flush_para(&mut para, &mut blocks);
            blocks.push(MdBlock {
                kind: "hr".into(),
                text: Default::default(),
                lang: Default::default(),
                prefix: Default::default(),
                copied: false,
            });
        } else if let Some(h) = trimmed.strip_prefix("### ") {
            flush_para(&mut para, &mut blocks);
            blocks.push(MdBlock {
                kind: "h3".into(),
                text: h.trim().into(),
                lang: Default::default(),
                prefix: Default::default(),
                copied: false,
            });
        } else if let Some(h) = trimmed.strip_prefix("## ") {
            flush_para(&mut para, &mut blocks);
            blocks.push(MdBlock {
                kind: "h2".into(),
                text: h.trim().into(),
                lang: Default::default(),
                prefix: Default::default(),
                copied: false,
            });
        } else if let Some(h) = trimmed.strip_prefix("# ") {
            flush_para(&mut para, &mut blocks);
            blocks.push(MdBlock {
                kind: "h1".into(),
                text: h.trim().into(),
                lang: Default::default(),
                prefix: Default::default(),
                copied: false,
            });
        } else if let Some(q) = trimmed.strip_prefix("> ") {
            flush_para(&mut para, &mut blocks);
            blocks.push(MdBlock {
                kind: "quote".into(),
                text: clean_inline(q.trim()).into(),
                lang: Default::default(),
                prefix: Default::default(),
                copied: false,
            });
        } else if let Some(b) = trimmed
            .strip_prefix("- ")
            .or_else(|| trimmed.strip_prefix("* "))
            .or_else(|| trimmed.strip_prefix("• "))
        {
            flush_para(&mut para, &mut blocks);
            blocks.push(MdBlock {
                kind: "bullet".into(),
                text: clean_inline(b.trim()).into(),
                lang: Default::default(),
                prefix: Default::default(),
                copied: false,
            });
        } else if let Some((num, rest)) = parse_numbered(trimmed) {
            flush_para(&mut para, &mut blocks);
            blocks.push(MdBlock {
                kind: "num".into(),
                text: clean_inline(rest).into(),
                lang: Default::default(),
                prefix: num.into(),
                copied: false,
            });
        } else {
            para.push(raw.to_string());
        }
    }

    if in_code {
        let idx = blocks.len();
        blocks.push(MdBlock {
            kind: "code".into(),
            text: code_lines.join("\n").into(),
            lang: code_lang.into(),
            prefix: Default::default(),
            copied: copied_block == Some(idx),
        });
    } else {
        flush_para(&mut para, &mut blocks);
    }

    if blocks.is_empty() && !src.is_empty() {
        blocks.push(MdBlock {
            kind: "p".into(),
            text: src.into(),
            lang: Default::default(),
            prefix: Default::default(),
            copied: false,
        });
    }

    blocks
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_headings_lists_quotes_and_code_blocks() {
        let md = "# Title\n\nHello world\n\n- bullet one\n1. step one\n> quote line\n\n```rust\nfn main() {}\n```";
        let blocks = parse_markdown_blocks(md, Some(5));
        assert_eq!(blocks.len(), 6);
        assert_eq!(blocks[0].kind.as_str(), "h1");
        assert_eq!(blocks[1].kind.as_str(), "p");
        assert_eq!(blocks[2].kind.as_str(), "bullet");
        assert_eq!(blocks[3].kind.as_str(), "num");
        assert_eq!(blocks[3].prefix.as_str(), "1");
        assert_eq!(blocks[4].kind.as_str(), "quote");
        assert_eq!(blocks[5].kind.as_str(), "code");
        assert_eq!(blocks[5].lang.as_str(), "rust");
        assert!(blocks[5].copied);
    }

    #[test]
    fn cleans_inline_bold_and_links_preserving_code() {
        let out = clean_inline("See **docs** (`a**b`) and [Aya](https://aya.local).");
        assert_eq!(out, "See docs (`a**b`) and Aya (https://aya.local).");
    }
}
