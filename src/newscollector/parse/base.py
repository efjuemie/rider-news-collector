from dataclasses import dataclass, field


@dataclass
class ParseResult:
    parser_name: str
    parser_version: str
    template_id: str | None = None
    title: str | None = None
    subtitle: str | None = None
    body_text: str = ""
    paragraphs: list[str] = field(default_factory=list)
    body_html: str | None = None
    author_raw: str | None = None
    source_raw: str | None = None
    published_at_raw: str | None = None
    section: str | None = None
    edition: str | None = None
    images: list[dict[str, str | None]] = field(default_factory=list)
    quality_status: str = "unavailable"
    quality_warnings: list[str] = field(default_factory=list)
    intro_title: str | None = None
    source_id: str | None = None
    carrier: str | None = None

    def set_body(self, text: str):
        self.paragraphs = [line.strip() for line in text.splitlines() if line.strip()]
        self.body_text = "\n".join(self.paragraphs)
