fn main() {
    let source = "→ λ ⊔ ↦ ∧ ∨ ⊤ ⊥";
    for (token, span) in antt_text::lexer::lex(source, 0, source.len()).unwrap() {
        println!("{}:{}:{}", span.start, span.end, token.describe());
    }
}
