$env:HTTP_PROXY = ""
$env:HTTPS_PROXY = ""
$env:ALL_PROXY = ""
$env:GIT_HTTP_PROXY = ""
$env:GIT_HTTPS_PROXY = ""
$env:HOST = "127.0.0.1"
$env:PORT = "5001"
$env:TRANSCRIBE_PROVIDER = "openai"
$env:SUMMARY_PROVIDER = "openai"
$env:OPENAI_TRANSCRIBE_MODEL = "gpt-4o-transcribe"
$env:OPENAI_SUMMARY_MODEL = "gpt-4.1-mini"
$env:ALLOW_GEMINI_FALLBACK = "0"

python seminotes.py
