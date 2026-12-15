from urllib.parse import urlsplit

from lxml import html

from .base import ParseResult


def _field(root, xpath):
    if not xpath:
        return None
    value = root.xpath(xpath)
    if isinstance(value, list):
        if not value:
            return None
        value = value[0]
    if hasattr(value, "text_content"):
        value = value.text_content()
    return str(value).strip() or None


def extract(text: str, url: str, templates: list[dict], source_id=None) -> ParseResult | None:
    host = urlsplit(url).hostname or ""
    missed = None
    for tpl in templates:
        scope = tpl.get("source_scope") or tpl.get("only_source")
        if scope and scope != source_id:
            continue
        if tpl.get("source_id") == "people_cn" and host == "data.people.com.cn":
            continue
        if tpl.get("verified") is not True or not any(
            host == d or host.endswith("." + d) for d in tpl["domains"]
        ):
            continue
        if not urlsplit(url).path.startswith(tpl.get("path_prefix", "")):
            continue
        root = html.fromstring(text)
        if tpl.get("match_xpath") and not root.xpath(tpl["match_xpath"]):
            continue
        meta = {key: _field(root, tpl.get(key + "_xpath")) for key in
                ("title", "subtitle", "author", "source", "published_at", "section", "edition")}
        result = ParseResult("template", str(tpl.get("version", "1")), tpl["id"],
                             meta["title"], meta["subtitle"], author_raw=meta["author"],
                             source_raw=meta["source"], published_at_raw=meta["published_at"],
                             section=meta["section"], edition=meta["edition"],
                             intro_title=_field(root, tpl.get("intro_title_xpath")),
                             source_id=tpl.get("source_id"), carrier=tpl.get("carrier"))
        posters = []
        if result.source_id == "workercn_grrb" and result.title and result.source_raw and result.published_at_raw:
            posters = root.xpath('//div[@id="imgs"]//img[normalize-space(@src)]/@src')
        for xpath in tpl.get("remove_xpaths", []):
            for node in root.xpath(xpath):
                node.drop_tree()
        bodies = root.xpath(tpl["body_xpath"])
        if not bodies:
            missed = result
            continue
        blocks, markup = [], []
        selected = set(bodies)
        for body in bodies:
            if any(parent in selected for parent in body.iterancestors()):
                continue
            for noise in body.xpath(".//script|.//style|.//noscript"):
                noise.drop_tree()
            for node in body.iter():
                if node.text:
                    node.text = node.text.replace("\n", "")
                if node.tail and node is not body:
                    node.tail = node.tail.replace("\n", "")
            markup.append(html.tostring(body, encoding="unicode", with_tail=False))
            for image in body.xpath(".//img[@src]"):
                caption = _field(image, "ancestor::figure[1]/figcaption")
                result.images.append({"url": image.get("src"), "caption": caption})
            # Mark block boundaries in place so direct text and child tails stay in DOM order.
            for node in body.xpath(".//p|.//div|.//li|.//br"):
                if node.tag != "br":
                    node.text = "\n" + (node.text or "")
                node.tail = "\n" + (node.tail or "")
            blocks.append(body.text_content())
        result.set_body("\n".join(blocks))
        result.body_html = "\n".join(markup)
        if result.body_text:
            return result
        if posters and root.xpath('//div[@id="ccontent"]'):
            result.images.extend({"url": src, "caption": None} for src in posters)
            result.quality_status = "needs_review"
            result.quality_warnings.append("image_only")
            return result
        missed = result
    if missed is not None:
        missed.quality_status = "needs_review"
        missed.quality_warnings.append("template_miss")
    return missed
