"""Stand-in for the server's HTTP client. The engine makes no network calls inside the plugin."""


def post(*a, **kw):
    raise RuntimeError('the Lignd engine does not make network calls inside the plugin')


post_raw = get = post
