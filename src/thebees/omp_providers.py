"""What omp 19.0.1 ships: the provider ids a local omp seat may not name, and the variables that carry their credentials.

Read from the rules file embedded in that omp binary (its `auth.providers` and `providers` tables), so a seat is refused
when it names a provider omp reaches over the internet. Providers omp runs on this machine are not listed. A provider a
profile defines itself, such as `gpu-box`, is the user's own and is allowed. tests/test_isolate_real.py compares this list
with the installed omp when THEBEES_REAL_BINARIES=1."""

OMP_VERSION = "19.0.1"
OMP_LOCAL_PROVIDERS = frozenset("apple llama.cpp lm-studio local ollama vllm".split())
OMP_CLOUD_PROVIDERS = frozenset("""
    abliteration aiand aimlapi alibaba-coding-plan alibaba-token-plan amazon-bedrock anthropic antigravity-cli azure
    baseten bedrock-mantle bifrost cerebras charm-hyper chutes cline-pass cloudflare-ai-gateway cloudflare-workers-ai
    commandcode coralbricks coreweave cursor deepinfra deepseek devin devin-cli devin-windsurf exa factory-droid
    firepass fireworks github-copilot gitlab-duo gitlab-duo-agent gmi-cloud google google-antigravity
    google-gemini-cli google-vertex groq helmcode huggingface inception kagi kilo kimi-code kiro liquid litellm meta
    minimax minimax-code minimax-code-cn mistral modal modular moonshot muse-code nace nanogpt novita nvidia
    ollama-cloud openai openai-codex openai-codex-device opencode-go opencode-zen openrouter otari parallel perplexity
    qianfan qwen-portal sakana sambanova scaleway siliconflow siliconflow-cn singularityapi-dev singularityapi-tech
    snowflake stencil stepfun synthetic tavily together typesafe umans venice vercel-ai-gateway wafer-serverless web
    xai xai-oauth xiaomi xiaomi-token-plan-ams xiaomi-token-plan-cn xiaomi-token-plan-sgp yolo-auto zai
    zai-coding-plan zenmux zhipu-coding-plan
""".split())
OMP_ENV = frozenset("""
    ABLITERATION_API_KEY ABLIT_KEY AIAND_API_KEY AIMLAPI_API_KEY AI_GATEWAY_API_KEY ALIBABA_CODING_PLAN_API_KEY
    ALIBABA_TOKEN_PLAN_API_KEY ANTHROPIC_API_KEY AWS_BEARER_TOKEN_BEDROCK AZURE_OPENAI_API_KEY
    BAILIAN_TOKEN_PLAN_API_KEY BASETEN_API_KEY BIFROST_API_KEY BRAVE_API_KEY CEREBRAS_API_KEY CHARM_HYPER_API_KEY
    CHUTES_API_KEY CLINE_API_KEY CLOUDFLARE_AI_GATEWAY_API_KEY CLOUDFLARE_API_TOKEN CLOUDFLARE_AUTH_TOKEN
    COMMANDCODE_API_KEY COMMAND_CODE_API_KEY COPILOT_GITHUB_TOKEN CORALBRICKS_API_KEY CORAL_API_KEY COREWEAVE_API_KEY
    CURSOR_ACCESS_TOKEN CURSOR_API_KEY DEEPINFRA_API_KEY DEEPSEEK_API_KEY DEVIN_API_KEY EXA_API_KEY FIRECRAWL_API_KEY
    FIREPASS_API_KEY FIREWORKS_API_KEY FOUNDRY_BASE_URL FUGU_API_KEY GEMINI_API_KEY GITLAB_CLIENT_ID
    GITLAB_REDIRECT_URI GITLAB_TOKEN GMI_API_KEY GROQ_API_KEY HELMCODE_API_KEY HF_TOKEN HUGGINGFACE_HUB_TOKEN
    HYPER_API_KEY INCEPTION_API_KEY KAGI_API_KEY KEENABLE_API_KEY KILO_API_KEY KIMI_API_KEY KIMI_CODE_OAUTH_HOST
    KIMI_OAUTH_HOST KIRO_API_KEY LIQUID_API_KEY LITELLM_API_KEY LLAMA_CPP_API_KEY LM_STUDIO_API_KEY META_API_KEY
    MINIMAX_API_KEY MINIMAX_CODE_API_KEY MINIMAX_CODE_CN_API_KEY MISTRAL_API_KEY MODAL_PROXY_TOKEN MODEL_API_KEY
    MODULAR_API_KEY MOONSHOT_API_KEY NACE_API_KEY NANO_GPT_API_KEY NOVITA_API_KEY NVIDIA_API_KEY OLLAMA_API_KEY
    OLLAMA_CLOUD_API_KEY OMP_PROFILE OPENAI_API_KEY OPENAI_CODEX_OAUTH_TOKEN OPENCODE_API_KEY OPENROUTER_API_KEY
    OTARI_API_KEY OTARI_BASE_URL PARALLEL_API_KEY PERPLEXITY_API_KEY PERPLEXITY_COOKIES PI_PLAN_MODEL PI_SLOW_MODEL
    PI_SMOL_MODEL QIANFAN_API_KEY QWEN_OAUTH_TOKEN QWEN_PORTAL_API_KEY SAKANA_API_KEY SAMBANOVA_API_KEY SCW_API_KEY
    SCW_SECRET_KEY SILICONFLOW_API_KEY SILICONFLOW_CN_API_KEY SINGULARITYAPI_DEV_API_KEY SINGULARITYAPI_TECH_API_KEY
    SNOWFLAKE_PAT SOFYA_API_KEY STENCIL_API_KEY STENCIL_AUTH_URL STENCIL_BASE_URL STENCIL_CLIENT_ID
    STENCIL_REDIRECT_URI STEPFUN_API_KEY SYNTHETIC_API_KEY TAVILY_API_KEY TINYFISH_API_KEY TOGETHER_API_KEY
    TYPESAFE_API_KEY UMANS_AI_CODING_PLAN_API_KEY UMANS_WEBSEARCH_PROVIDER VENICE_API_KEY VERCEL_AI_GATEWAY_API_KEY
    VLLM_API_KEY WAFER_SERVERLESS_API_KEY WANDB_API_KEY XAI_API_KEY XAI_OAUTH_TOKEN XIAOMI_API_KEY
    XIAOMI_TOKEN_PLAN_AMS_API_KEY XIAOMI_TOKEN_PLAN_CN_API_KEY XIAOMI_TOKEN_PLAN_SGP_API_KEY YOLO_AUTO_API_KEY
    ZAI_API_KEY ZAI_OAUTH_AUTHORIZE_URL ZAI_OAUTH_CLIENT_ID ZAI_OAUTH_REDIRECT_URI ZAI_OAUTH_TOKEN_URL ZENMUX_API_KEY
    ZHIPU_API_KEY
""".split())
