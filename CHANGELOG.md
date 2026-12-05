# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-12-05

First version.

### Added
- `Simulator`: AWS Lambda behind boto3's own clients, through botocore's
  `before-call` event.
- 21 operations: functions, code and configuration updates, versions, aliases, Invoke, concurrency, tags
  ([reference](docs/reference.md)), with Python handlers run in a child process.
- Recordings of real AWS Lambda as the test suite; scenario files written by Google Gemini, each scored once
  before the engine was changed for it ([comparison](docs/comparison.md)).
- [docs/real-lambda-findings.md](docs/real-lambda-findings.md).

[0.1.0]: https://github.com/phungmanhcuong/aws-lambda-simulator/commits/main
