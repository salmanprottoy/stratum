# Build context is the repository root.
FROM golang:1.27-alpine AS build
WORKDIR /src
COPY services/ingest-api/go.mod services/ingest-api/go.sum ./
RUN go mod download
COPY services/ingest-api/ ./
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/api ./cmd/api \
 && CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/relay ./cmd/relay \
 && CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/migrate ./cmd/migrate \
 && CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/seed ./cmd/seed

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /out/ /
COPY migrations /migrations
USER nonroot:nonroot
EXPOSE 8080 9090
CMD ["/api"]
