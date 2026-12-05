"""Stand-in for the server's settings. Inside the plugin every reader is the deterministic rules reader:
no model is ever called from a customer's call path."""
BINDING_EPSILON_S = 90
LABELER = 'rules'
EXTRACTOR = 'rules'
EXTRACT_MODE = 'vote'
MODEL_PROVIDERS = ('openai', 'groq', 'anthropic')
ANTHROPIC_API_KEY = ''
ANTHROPIC_MODEL = ''


def env(name: str, default: str = '') -> str:
    return default


def chat_api(provider: str):
    return None
