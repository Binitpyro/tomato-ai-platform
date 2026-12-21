from common.config import Settings


def test_values_come_from_the_environment():
    settings = Settings.from_env({"TOMATO_EVAL_HOOKS": "1", "HOOK_TEAM_RPM": "7", "OTHER": "x"})
    assert settings.tomato_eval_hooks is True
    assert settings.hook_team_rpm == 7


def test_blank_means_default():
    settings = Settings.from_env({"TOMATO_EVAL_HOOKS": "", "FX_INR_PER_USD": "", "REDIS_URL": ""})
    assert settings == Settings()
    assert settings.tomato_eval_hooks is False


def test_secrets_never_show_in_a_printed_settings_object():
    settings = Settings.from_env({"GROQ_API_KEY": "fake-key-value", "ADMIN_PASSWORD": "fake-pass"})
    assert "fake" not in repr(settings) + str(settings.model_dump())
    assert settings.groq_api_key.get_secret_value() == "fake-key-value"
