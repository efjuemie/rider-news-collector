import json
import re

from lxml import html

ATTRS = "translate(concat(@class,' ',@id),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')"
TOKENS = f"concat(' ',normalize-space({ATTRS}),' ')"
# Only whole container tokens match. State classes such as no-comments are not containers.
COMMENT_TOKENS = ("comment comments reply replies discuss reply-list discuss-list replylist discusslist "
                  "comment-list commentlist comment-box commentbox comment-area comment-section comment-wrap "
                  "comments-list commentslist comments-box comments-area comments-section comments-wrap").split()
COMMENT_STATES = set("no-comments comments-closed has-comments comments-open allow-comments "
                     "comment-enabled comment-disabled".split())
REMOVABLE = "//body//*[not(self::article or self::main or .//article or .//main) and ("
COMMENT_XPATH = REMOVABLE + " or ".join(f"contains({TOKENS},' {t} ')" for t in COMMENT_TOKENS) + ")]"
SUMMARY_XPATH = REMOVABLE + " or ".join(
    f"contains({ATTRS},'{word}')" for word in ("summary", "abstract", "digest", "description")
) + " or @itemprop='description')]"
NOISE_XPATHS = [COMMENT_XPATH, SUMMARY_XPATH]
SUMMARY = re.compile(r"^\s*(?:(?:摘要|内容摘要|内容提要)\s*[:：]|【摘要】)")
ARTICLE_TYPES = {"NewsArticle", "Article", "ReportageNewsArticle", "BlogPosting"}


def engine_html(text: str) -> str:
    # Third-party engines apply their own comment filters after our XPath cleanup.
    if "comment" not in text.lower():
        return text
    root = html.document_fromstring(text)
    for node in root.xpath("//*[@class or @id]"):
        for key in ("class", "id"):
            tokens = node.get(key, "").split()
            keep = [token for token in tokens if token.lower() not in COMMENT_STATES]
            if len(keep) != len(tokens):
                node.set(key, " ".join(keep))
    return html.tostring(root, encoding="unicode")


def clean_page(root):
    removed = []
    for reason, xpath in zip(("comment_only", "summary_only"), NOISE_XPATHS):
        for node in root.xpath(xpath):
            node.drop_tree()
            if reason not in removed:
                removed.append(reason)
    # Remove the smallest labelled block, leaving independent article siblings intact.
    for node in root.xpath("//body|//div|//section|//article|//main|//p|//aside")[::-1]:
        label = node.text_content().strip()
        if SUMMARY.match(label) and not node.xpath(".//article|.//main|.//section|.//div|.//p[2]"):
            if node.tag in ("body", "main", "article"):
                return "", ["summary_only"]
            if node.tag == "p" and SUMMARY.fullmatch(label):
                following = node.getnext()
                if following is not None and following.tag == "p" and not following.xpath(".//article|.//main"):
                    following.drop_tree()
            node.drop_tree()
            if "summary_only" not in removed:
                removed.append("summary_only")
    if removed:
        blocks = root.xpath("//article|//main|//p|//*[@itemprop='articleBody']|"
                            "//*[contains(@class,'content') or contains(@id,'content') or contains(@class,'body')]")
        if not any(text.strip() for block in blocks for text in block.xpath(
                ".//text()[not(ancestor::h1 or ancestor::header or ancestor::footer or ancestor::script or ancestor::nav)]")):
            return "", removed
    return html.tostring(root, encoding="unicode"), []


def _published(data):
    if isinstance(data, list):
        for item in data:
            if value := _published(item):
                return value
    if isinstance(data, dict):
        value = data.get("datePublished")
        types = data.get("@type", [])
        types = types if isinstance(types, list) else [types]
        if (any(isinstance(t, str) and t.rsplit("/", 1)[-1] in ARTICLE_TYPES for t in types)
                and isinstance(value, str) and value.strip()):
            return value.strip()
        return _published(data.get("@graph"))


SECONDARY = re.compile(r"footer|sidebar|aside|related|recommend|(?:^|[\s_-])(?:hot|rank|widget)", re.I)
UPDATE = re.compile(r"更新时间|最后更新|更新于")
PUBLICATION = re.compile(r"(?:^|[\s_-])(?:pub(?:lish(?:ed)?)?[-_]?(?:time|date)|publish(?:ed)?|datepublished)(?:$|[\s_-])", re.I)
META_CONTAINER = re.compile(r"(?:^|[\s_-])(?:meta|byline|date)(?:$|[\s_-])", re.I)


def _secondary(node):
    return any(el.tag in ("footer", "aside", "nav") or
               SECONDARY.search(f"{el.get('class', '')} {el.get('id', '')}")
               for el in (node, *node.iterancestors()))


def _update_label(node):
    previous = node.getprevious()
    prefix = node.getparent().text if previous is None else previous.tail or previous.text_content()
    return UPDATE.search(node.text_content()) or UPDATE.search((prefix or "").strip()[-12:])


def _publication_time(node):
    def attrs(el):
        return f"{el.get('class', '')} {el.get('id', '')}"

    if node.get("itemprop") == "datePublished" or PUBLICATION.search(attrs(node)):
        return True
    paragraph = next(node.iterancestors("p"), None)
    if paragraph is not None:
        line = paragraph.text_content().strip()
        value = node.text_content().strip()
        if line != value:
            return re.sub(r"^(?:发布时间|发布日期|发布于)\s*[:：]?\s*", "", line) == value
    for parent in node.iterancestors():
        markers = attrs(parent)
        if parent.get("itemprop") == "articleBody" or re.search(r"content|article[-_]?body", markers, re.I):
            return False
        if parent.tag == "header" or PUBLICATION.search(markers) or META_CONTAINER.search(markers):
            return True
    return False


def _people_body(node):
    return any(el.tag == "p" or el.get("itemprop") == "articleBody"
               or el.get("id") in ("rm_txt_zw", "rwb_zw", "ozoom", "FontZoom")
               or {"rm_txt_con", "box_con"}.intersection(el.get("class", "").split())
               for el in (node, *node.iterancestors()))


def metadata(root, *, source_id=None):
    date = source = None
    people = source_id == "people_cn"
    for meta in root.xpath("//meta[@content]"):
        if _secondary(meta) or (people and _people_body(meta)):
            continue
        key = (meta.get("property") or meta.get("name") or meta.get("itemprop") or "").lower()
        value = meta.get("content").strip()
        if key in ("article:published_time", "pubdate", "publishdate", "datepublished"):
            date = date or value
        if key == "source":
            source = source or value
    for script in root.xpath("//script[@type='application/ld+json']"):
        if _secondary(script):
            continue
        try:
            date = date or _published(json.loads(script.text or ""))
        except (ValueError, RecursionError):
            continue
    for node in root.xpath("//time[@datetime]"):
        if not _secondary(node) and not _update_label(node) and _publication_time(node):
            date = date or node.get("datetime").strip()
    if people:
        for node in root.xpath("//body//*[@class]"):
            if not {"channel", "col-1-1"}.intersection(node.get("class").split()):
                continue
            if _people_body(node) or _secondary(node):
                continue
            line = "".join(t for t in node.xpath(".//text()[not(ancestor::script or ancestor::style)]")
                           if not _people_body(t.getparent()))
            if match := re.search(r"来源\s*[:：]\s*([^|｜]+)", line):
                source = source or match[1]
            if match := re.match(r"\s*(\d{4}[-年/.]\d{1,2}[-月/.]\d{1,2}日?(?:\s*\d\d?:\d\d(?::\d\d)?)?)", line):
                date = match[1]
        return date or None, clean_source(source)
    for node in root.xpath("//body//*[not(self::script or self::style) and not(ancestor::footer)]"):
        if not (node.text or "").strip().startswith(("来源", "发布时间", "发布日期", "日期")):
            continue
        if _secondary(node):
            continue
        label = node.text_content().strip()
        if match := re.match(r"来源\s*[:：]\s*(.+)", label):
            source = source or match[1]
        if _update_label(node):
            continue
        if node.xpath("ancestor::header") or not node.xpath(
            "ancestor-or-self::p|ancestor-or-self::*[@itemprop='articleBody']"
        ):
            if match := re.match(r"(?:发布时间|发布日期|日期)\s*[:：]\s*(\d{4}[-年/.]\d{1,2}[-月/.]\d{1,2}日?(?:\s+\d\d?:\d\d(?::\d\d)?)?)", label):
                date = date or match[1]
    return date or None, clean_source(source, preserve_spaces=False)


def clean_source(value, *, preserve_spaces=True):
    if not value:
        return None
    value = re.sub(r"^\s*来源\s*[:：]\s*", "", value.strip())
    separator = r"[。.,，;；|｜()（）]" if preserve_spaces else r"[。.,，;；\s|｜()（）]"
    return re.split(separator, value, maxsplit=1)[0][:30].strip() or None
