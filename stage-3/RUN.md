# Exposure Stage 3

Build and run the service from the result repository:

```sh
docker build -t exposure-stage-3 band-work/result/stage-3
docker run --rm -e PORT=8080 -p 8080:8080 exposure-stage-3
```

The service stores its durable state at `/data/state.json` inside the container. Set
`EXPOSURE_DATA` to another path when running it outside Docker. A healthy instance answers
`GET /health` with a JSON status response. The tokenless operations page is served at
`GET /dashboard` and calls same-origin `/summary` and `/exposures` after the operator enters the ops token.
