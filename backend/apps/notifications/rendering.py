from html import escape
from urllib.parse import urlparse
from .policy import control, live_runtime


def render(message):
    config = control()
    event = message.event
    title = event.payload.get('title', event.kind.replace('_', ' ').capitalize())
    subject = f'{config.product_name}: {title}'
    if event.urgent:
        subject = 'URGENT - ' + subject
    beta = config.beta_label or config.mode == 'BETA' or event.kind == 'test' or live_runtime()
    if beta:
        subject = '[BETA TEST MESSAGE] ' + subject
    path = event.payload.get('path', '/')
    if not isinstance(path, str) or not path.startswith('/') or path.startswith('//'):
        path = '/'
    base = config.application_url.rstrip('/')
    if urlparse(base).scheme not in ('http', 'https'):
        base = ''
    text = '\n\n'.join(filter(None, [
        'BETA TEST MESSAGE' if beta else '',
        'URGENT' if event.urgent else '', title,
        event.payload.get('recipient_descriptions', {}).get(str(message.recipient_id), event.payload.get('description', '')),
        f'Do not reply to this email. To respond or take action, open {config.product_name} using the link below.',
        base + path,
        'Notification rules: ' + base + '/notifications',
        config.footer_text,
        ('Support: ' + config.support_url) if config.support_url else '',
    ]))
    html = ('<div>' + ('<img alt="' + escape(config.product_name, quote=True) + '" src="' + escape(config.logo_url, quote=True) + '" width="120">' if config.logo_url.startswith('https://') else '')) + ''.join(('<p><a href="' + escape(line, quote=True) + '">Open ' + escape(config.product_name) + '</a></p>' if line == base + path and base else '<p>' + escape(line) + '</p>') for line in text.split('\n\n')) + '</div>'
    return {'from': f'{config.sender_name} <{config.sender_email}>',
            'to': [message.email], 'subject': subject, 'text': text, 'html': html}
