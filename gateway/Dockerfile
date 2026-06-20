FROM golang:1.22-bookworm AS builder

WORKDIR /src
COPY go.mod ./
COPY *.go ./

ENV GOPROXY=direct
ENV GOSUMDB=off

RUN go mod tidy && go build -o /out/gateway .

FROM gcr.io/distroless/base-debian12

COPY --from=builder /out/gateway /gateway

EXPOSE 8080
ENTRYPOINT ["/gateway"]
