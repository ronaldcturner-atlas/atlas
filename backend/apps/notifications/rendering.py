from html import escape
from urllib.parse import urlparse
from .policy import control, live_runtime


def render(message):
    config = control()
    event = message.event
    copy = event.payload.get("recipient_content", {}).get(
        str(message.recipient_id), event.payload.get("content", {}))

    def substitute(value):
        return value.replace("{product}", config.product_name)

    title = copy.get("subject") or event.payload.get("title", event.kind.replace("_", " ").capitalize())
    subject = f"{config.product_name}: {title}"
    if event.urgent:
        subject = "URGENT - " + subject
    beta = config.beta_label or config.mode == "BETA" or event.kind == "test" or live_runtime()
    if beta:
        subject = "[BETA TEST MESSAGE] " + subject
    path = copy.get("path") or event.payload.get("path", "/")
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        path = "/"
    base = config.application_url.rstrip("/")
    if urlparse(base).scheme not in ("http", "https"):
        base = ""
    link = base + path
    if copy:
        body = [substitute(copy["body"])]
    else:
        body = [title, event.payload.get("recipient_descriptions", {}).get(
            str(message.recipient_id), event.payload.get("description", ""))]
    paragraphs = list(filter(None, [
        "BETA TEST MESSAGE" if beta else "",
        "URGENT" if event.urgent else "",
        *body,
        "Do not reply to this email. " + substitute(copy.get(
            "instruction", "To respond or take action, open {product} using the link below.")),
        link,
        "Notification rules: " + base + "/notifications",
        config.footer_text,
        ("Support: " + config.support_url) if config.support_url else "",
    ]))
    html_parts = ["<div>"]
    if config.logo_url.startswith("https://"):
        html_parts.append(
            f'<img alt="{escape(config.product_name, quote=True)}" '
            f'src="{escape(config.logo_url, quote=True)}" width="120">')
    for paragraph in paragraphs:
        if paragraph == link and base:
            label = substitute(copy.get("button", "Open {product}"))
            html_parts.append(f'<p><a href="{escape(link, quote=True)}">{escape(label)}</a></p>')
        else:
            html_parts.append("<p>" + escape(paragraph).replace("\n", "<br>") + "</p>")
    html_parts.append("</div>")
    return {"from": f"{config.sender_name} <{config.sender_email}>",
            "to": [message.email], "subject": subject,
            "text": "\n\n".join(paragraphs), "html": "".join(html_parts)}
