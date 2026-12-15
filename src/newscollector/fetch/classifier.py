import re
from urllib.parse import urlsplit

from lxml import etree, html

from ..parse.evidence import COMMENT_XPATH

RESTRICTED = ("mp.weixin.qq.com", "toutiao.com", "toutiao.cn", "baijiahao.baidu.com")
RETRY_HINT = r"(?:请稍后(?:再试|重试|再访问)[。！!.\s]*)?"
RATE_PROMPT = re.compile(r"(?:429\s*[-:：]?\s*)?(?:(?:您的?)?(?:访问|请求)过于频繁|"
                         r"(?:系统|服务器|网站)繁忙|too many requests)[，,。！!.\s]*" + RETRY_HINT, re.I)
WALL = re.compile(r"请输入验证码|安全验证|完成验证|请先登录|登录后[才可]*阅读|"
                  r"登录后查看|付费阅读|付费后|订阅后|会员专享|扫码登录|captcha|paywall", re.I)
FULL_TEXT_GATE = re.compile(r"开通会员阅读全文|付费阅读全文|购买后查看全文|请登录后查看全文|本文为付费内容|继续阅读请登录")


BODY_XPATH = ('//*[@id="FontZoom" or @id="ozoom" or @id="articleContent" or '
              'contains(concat(" ",normalize-space(@class)," ")," detail_con ")]')


def has_news_body(root):
    for node in root.xpath(BODY_XPATH + ' | //div[contains(concat(" ",normalize-space(@class)," ")," article ")]'):
        text = "".join(node.xpath(".//text()[not(ancestor::script or ancestor::style or ancestor::form)]"))
        text = re.sub(r"\s+", "", text)
        # Quoted warnings in a report are not instructions to the reader.
        if re.search(r"访问量过大|输入下方字符|人机验证|请完成验证|请输入验证码|安全验证", re.sub(r"“[^”]*”", "", text)):
            continue
        if (len(re.findall(r"\w", text)) >= 16
                and not re.match(r"请输入验证码|校验验证码|请先登录|您尚未登录|加载中", text)):
            return True
    return False


def visible_control(node):
    while node is not None:
        if (node.tag in ("footer", "aside", "nav", "template", "noscript")
                or node.get("id", "").lower() == "footer" or "footer" in node.classes
                or "hidden" in node.attrib or node.get("type", "").lower() == "hidden"
                or node.get("aria-hidden", "").lower() == "true"
                or re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", node.get("style", ""), re.I)):
            return False
        node = node.getparent()
    return True


def verification_wall(root):
    verification_title = any(re.fullmatch(r"\s*(?:校验验证码|请输入验证码|人机验证|安全验证)\s*", t)
                             for t in root.xpath("//title/text()"))
    if verification_title and root.xpath('//*[@id="FontZoom" and not(normalize-space())]'):
        return True
    news = has_news_body(root)
    if news:
        for form in root.xpath("//footer//form | //aside//form | //nav//form"):
            if ("login" in (form.get("action", "") + form.get("id", "")).lower()
                    or any(t.lower() == "password" for t in form.xpath(".//input/@type"))):
                form.drop_tree()
    marker = re.compile(r"validatecode|captcha|verifycode", re.I)
    field = image = button = False
    for node in root.xpath("//form | //input | //img | //button"):
        if not visible_control(node):
            continue
        if node.tag == "form" and marker.search(node.get("action", "")):
            return True
        if node.tag == "input" and node.get("type", "").lower() not in ("button", "submit", "image"):
            field |= any(marker.fullmatch(node.get(key, "")) is not None for key in ("id", "name"))
        elif node.tag == "img":
            image |= any(marker.search(node.get(key, "")) is not None or "验证码" in node.get(key, "")
                         for key in ("src", "id", "alt"))
        elif node.tag in ("button", "input"):
            button = True
    if field and (image or button):
        return True
    if news:
        return False
    prompt = "".join(root.xpath("//body//text()[not(ancestor::script or ancestor::style or ancestor::footer)]"))
    prompt = re.sub(r"\s+", "", prompt)
    if len(prompt) <= 120 and "完成安全验证" in prompt:
        return True
    return (field or image or verification_title
            or any(re.sub("[_-]", "", v).lower() == "loginform" for v in root.xpath("//form/@id")))


def missing_article_prompt(text, root=None):
    if "不存在" not in text:
        return False
    if root is None:
        root = html.document_fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", text))
        if verification_wall(root):
            return False
    content = "".join(root.xpath("//text()[not(ancestor::head)]")).strip()
    return (re.fullmatch(r"(?:此|该)?(?:信息|文章)不存在[。！!]?", content) is not None
            and not root.xpath(BODY_XPATH + " | //article | //*[@id='ccontent' or @class='ccontent']"))


def classify_page(url: str, final_url: str, status_code: int | None, text: str) -> str:
    if status_code is None or status_code in (408, 418):
        return "transient_error"
    if status_code == 429:
        return "rate_limited"
    if 300 <= status_code < 400:
        return "redirect"
    if status_code in (404, 410):
        return "not_found"
    if status_code == 401:
        return "waiting_auth"
    if status_code >= 500:
        return "transient_error"
    src, dst = urlsplit(url), urlsplit(final_url)
    if status_code in (402, 403, 451) or any(
        (part.hostname or "").endswith("." + domain) or part.hostname == domain
        for part in (src, dst) for domain in RESTRICTED
    ):
        return "blocked_or_paywall"
    if (src.path.strip("/") or src.query) and url != final_url and not dst.query and (
        dst.path in ("", "/") or re.fullmatch(r"/index\.html?", dst.path)
    ):
        return "home_redirect"
    if not text.strip():
        return "js_shell"
    try:
        root = html.document_fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", text))
    except (etree.ParserError, ValueError):
        return "js_shell"
    if verification_wall(root):
        return "captcha"
    scripted = root.xpath("//script|//*[@id='app' or @id='root' or @id='__next']")
    noaccess = any(re.fullmatch(r"\s*(?:window\.)?noaccess\s*\(\s*\)\s*;?\s*", script, re.I)
                   for script in root.xpath("//script/text() | //@onload"))
    for node in root.xpath("//script|//style|//noscript|//footer|" + COMMENT_XPATH):
        node.drop_tree()
    for node in root.xpath("//p|//div|//a|//button|//span"):
        label = "".join(node.text_content().split())
        if len(label) <= 30 and FULL_TEXT_GATE.fullmatch(label):
            return "blocked_or_paywall"
    visible = root.text_content().strip()
    # Some papers close an empty body before the actual article.
    content = "".join(root.xpath("//text()[not(ancestor::head)]")).strip()
    prompt = re.sub(r"(?:请先)?登录后(?:查看|发表)评论", "", content).strip()
    if len(prompt) <= 120 and not root.xpath("//article[normalize-space()]"):
        if noaccess or re.fullmatch(r"noaccess\s*\(\s*\);?", prompt, re.I):
            return "waiting_auth"
        title = root.xpath("normalize-space(//title)")
        if RATE_PROMPT.fullmatch(prompt) or (RATE_PROMPT.fullmatch(title) and re.fullmatch(RETRY_HINT, prompt)):
            return "rate_limited"
    wall = root.xpath("//*[contains(concat(@id,' ',@class),'paywall')]") or any(
        visible_control(node) for node in root.xpath("//*[@id='captcha']"))
    login = root.xpath("""//input[@type='password']|//*[contains(concat(@id,' ',@class),'login-box')]|
        //form[contains(@action,'login') or contains(.,'登录') or contains(.,'付费')]""")
    prose = "".join(root.xpath("""//text()[not(ancestor::head or ancestor::form or ancestor::header
        or ancestor::aside or ancestor::nav)]"""))
    short_prompt = len(prompt) <= 80 and WALL.search(prompt) and re.match(
        r"^(?:请|需先|您需|本文需|登录|扫码|订阅|付费|会员|安全验证|完成验证|captcha|paywall)", prompt, re.I)
    if wall or (len(re.sub(r"\s+", "", prose)) < 120 and (login or FULL_TEXT_GATE.search(prompt) or short_prompt)):
        return "blocked_or_paywall"
    if missing_article_prompt(text, root):
        return "not_found"
    if status_code >= 400 or re.search(r"页面不存在|文章已删除|^404$|404\s*(?:not found|错误|页面)", visible[:120], re.I):
        return "not_found"
    if not content or (scripted and len(content) < 30 and
            (not root.xpath("//p[normalize-space()]") or re.match(r"加载中|正在加载|loading", content, re.I))):
        return "js_shell"
    return "article"
