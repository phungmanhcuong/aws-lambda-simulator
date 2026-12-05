# Security

## What the simulator does with your calls

Inside `with Simulator():` Lambda calls are answered in the process and nothing is sent to AWS. Other services are not
touched: an S3 or DynamoDB call made inside the block still goes to AWS with whatever credentials are configured. Use
fake credentials in tests so that a call that escapes cannot reach a real account.

After `stop()`, or outside the block, Lambda calls go to AWS again.

## Fixtures

The recordings in `tests/fixtures/real` come from a real account. Function names, account ids and request ids
are removed before a recording is saved, and a test fails if a 12-digit number or an access-key pattern appears
in any fixture. Handler sources in the scenarios are invented.

## Reporting a vulnerability

Please do not put exploit details in a public issue. Open an issue titled "Security contact" with no details, and
the maintainer will reply with a private channel. Then send the version or commit, what you observed, and how to
reproduce it.
