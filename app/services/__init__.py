"""Business logic. No FastAPI imports here (router → service → repository); raise
`app.core.errors.AppError` subclasses instead of HTTPException."""
