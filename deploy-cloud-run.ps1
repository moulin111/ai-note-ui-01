param(
  [string]$ProjectId,
  [string]$Region = "asia-northeast1",
  [string]$Service = "seminotes",
  [string]$Image = "",
  [string]$OpenaiSummaryModel = "gpt-5.4",
  [string]$GeminiSummaryModel = "gemini-3.5-flash"
)

if (-not $ProjectId) {
  throw "ProjectId is required. Example: .\deploy-cloud-run.ps1 -ProjectId your-gcp-project"
}

if (-not $Image) {
  $Image = "gcr.io/$ProjectId/$Service"
}

gcloud config set project $ProjectId
gcloud services enable run.googleapis.com artifactregistry.googleapis.com cloudbuild.googleapis.com secretmanager.googleapis.com
gcloud builds submit --tag $Image .
gcloud run deploy $Service `
  --image $Image `
  --region $Region `
  --platform managed `
  --allow-unauthenticated `
  --memory 1Gi `
  --cpu 1 `
  --timeout 3600 `
  --max-instances 3

gcloud run services update $Service `
  --region $Region `
  --update-env-vars "OPENAI_SUMMARY_MODEL=$OpenaiSummaryModel,GEMINI_SUMMARY_MODEL=$GeminiSummaryModel"
