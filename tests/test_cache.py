from bunkerweb_mcp.cache import CACHE_TTL


def test_cache_ttl_keys_match_cached_handlers() -> None:
    assert set(CACHE_TTL) == {
        "list_services",
        "get_service",
        "list_instances",
        "get_instance",
        "get_global_config",
        "list_bans",
    }
