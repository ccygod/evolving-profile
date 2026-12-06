"""Process-wide HTTP identity for stdlib ``urllib`` clients.

Some LLM gateways sit behind a CDN that rejects urllib's default
``Python-urllib/x.y`` User-Agent with 403 (Cloudflare error 1010). Direct
callers then see a hard failure, and the provider circuit breaker treats the
primary as down and silently routes all work to fallback models.

Importing this module installs an opener whose default User-Agent identifies
EP. Requests that set their own User-Agent keep it.
"""
import urllib.request

USER_AGENT = 'evolving-profile/1.0'


def install():
    opener = urllib.request.build_opener()
    opener.addheaders = [('User-Agent', USER_AGENT)]
    urllib.request.install_opener(opener)


install()
