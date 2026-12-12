"""Fork-only: a probe wrapper never replaces a usable runtime client in the shared cache."""


def test_probe_mode_does_not_cache_wrapped_client_or_evict_runtime_client(tmp_path, monkeypatch):
    """A probe wrapper must not replace a usable runtime client in the shared cache."""
    import agent.auxiliary_client as aux

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(aux, "_CLIENT_CACHE_MAX_SIZE", 1)
    runtime_key = aux._client_cache_key("runtime", async_mode=False, model="runtime-model")
    probe_key = aux._client_cache_key("probe", async_mode=False, model="probe-model")
    # Construct the real SDK client without credentials or a network request; the wrapper is
    # the shape returned by Codex/Responses routes during an availability probe.
    runtime_client = aux.CodexAuxiliaryClient(
        aux._load_openai_cls()(api_key="test", base_url="http://127.0.0.1:9/v1"),
        "runtime-model",
    )

    builds = []

    def resolve_probe_wrapper(*_args, **_kwargs):
        client = aux.CodexAuxiliaryClient(
            aux._create_openai_client(api_key="test", base_url="http://127.0.0.1:9/v1"),
            "probe-model",
        )
        builds.append(client)
        return client, "probe-model"

    aux.shutdown_cached_clients()
    try:
        aux._store_cached_client(runtime_key, runtime_client, "runtime-model")
        monkeypatch.setattr(aux, "resolve_provider_client", resolve_probe_wrapper)
        with aux.aux_probe_mode():
            probe_client, probe_model = aux._get_cached_client("probe", "probe-model")

        assert isinstance(probe_client, aux.CodexAuxiliaryClient)
        assert probe_model == "probe-model"
        with aux._client_cache_lock:
            assert aux._client_cache[runtime_key][0] is runtime_client
            assert probe_key not in aux._client_cache
        real_client, _ = aux._get_cached_client("probe", "probe-model")
        assert len(builds) == 2
        assert real_client is not None
        assert real_client is not probe_client
        assert isinstance(probe_client._real_client, aux._AuxProbeClientStub)
        assert not isinstance(real_client._real_client, aux._AuxProbeClientStub)
        assert real_client._real_client.responses is not None
        cached_client, _ = aux._get_cached_client("probe", "probe-model")
        assert cached_client is real_client
        assert len(builds) == 2
    finally:
        aux.shutdown_cached_clients()
