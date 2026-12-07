from kara.config import Settings


def test_defaults():
    settings = Settings()
    assert settings.database_url.startswith("sqlite")
    assert settings.llm_chain == ("groq",)
    assert settings.max_sources_cap == 10
    assert settings.auth_required is False
    assert settings.llm_timeout == 300.0
    assert settings.normal_reasoning_effort == "low"
    assert settings.deep_reasoning_effort == "high"


def test_effort_and_timeout_env_defaults(monkeypatch):
    from kara.config import get_settings

    monkeypatch.delenv("KARA_LLM_TIMEOUT", raising=False)
    monkeypatch.delenv("KARA_NORMAL_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("KARA_DEEP_REASONING_EFFORT", raising=False)
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.llm_timeout == 300.0
    assert settings.normal_reasoning_effort == "low"
    assert settings.deep_reasoning_effort == "high"
    get_settings.cache_clear()


def test_llm_ready_requires_a_chain_key():
    assert Settings(groq_api_key="k").llm_ready is True
    assert Settings(llm_chain=("groq", "openai"), openai_api_key="k").llm_ready is True
    assert Settings().llm_ready is False


def test_inferx_model_defaults_to_the_free_variant():
    assert Settings().inferx_model == "deepseek-v4.1-flash-1017-basic"


def test_llm_ready_accepts_inferx_key():
    assert Settings(llm_chain=("inferx",), inferx_api_key="ix_test").llm_ready is True
    assert Settings(llm_chain=("inferx",)).llm_ready is False


def test_search_provider_defaults_to_ddgs_chain():
    settings = Settings()
    assert settings.search_providers == ("ddgs",)
    assert settings.search_provider == "ddgs"


def test_search_provider_chain_env(monkeypatch):
    from kara.config import get_settings

    monkeypatch.setenv("KARA_SEARCH_PROVIDER", "serper, ddgs")
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.search_providers == ("serper", "ddgs")
    assert settings.search_provider == "serper"
    get_settings.cache_clear()


def test_serper_api_keys_env(monkeypatch):
    from kara.config import get_settings

    monkeypatch.setenv("SERPER_API_KEYS", " key-one , key-two ")
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.serper_api_keys == ("key-one", "key-two")
    assert settings.search_keys["serper"] == ("key-one", "key-two")
    get_settings.cache_clear()


def test_yada_ready_modes():
    assert Settings(yada_mode="off").yada_ready is False
    assert Settings(yada_mode="http", yada_api_url="http://yada:8000").yada_ready is True
    assert Settings(yada_mode="http").yada_ready is False
    assert Settings(yada_mode="import", yada_root="/tmp/yada").yada_ready is True
    assert Settings(yada_mode="import").yada_ready is False
