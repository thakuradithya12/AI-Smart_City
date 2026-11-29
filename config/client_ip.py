def get_client_ip(request):
    """Use the peer address appended by the directly exposed Caddy reverse proxy."""
    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded_for:
        # Caddy appends the connecting peer after any client-supplied forwarded values.
        return forwarded_for.split(",")[-1].strip() or request.META.get("REMOTE_ADDR")
    return request.META.get("REMOTE_ADDR")
