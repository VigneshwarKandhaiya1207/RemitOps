# PaymentsGatewayErrors

## Meaning

The payments gateway at 93.184.216.34 is returning errors. Its pods run on 10.128.4.17 and
10.128.4.18, behind the service at 172.30.12.5:8443.

## Escalation

Page the owner, jane.doe@acme.io, or call +91 98765 43210. Alerts also go to
payments-oncall@example.com, which is a shared list. If nobody answers, call
+1 650-253-0000 and quote the incident number 1703419200000.

## Diagnosis

A customer reported a failed payment with card 4111 1111 1111 1111 and IBAN
GB82 WEST 1234 5698 7654 32. Never paste customer details into the incident channel; the card
4111 1111 1111 1112 in the old ticket was mistyped and is not a real number.

The customer's ID numbers, 123-45-6789 and 2345 6789 0124, were attached by mistake.

Check the gateway's token:

```shell
curl -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJleGFtcGxlLXVzZXIifQ.c2lnbmF0dXJlLW5vdC1yZWFs" \
  https://10.128.4.17:8443/health
```

## Mitigation

Rotate the deploy key:

```text
-----BEGIN OPENSSH PRIVATE KEY-----
b3BlbnNzaC1rZXktdjEAAAAAexampleNotARealKey
-----END OPENSSH PRIVATE KEY-----
```

Then restart the gateway at commit 1f2ee10414166b51c494e4a6fb90a74056c2b455, image digest
sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f, at
2026-12-24T09:15:14Z. The AWS key AKIAIOSFODNN7EXAMPLE and the token
ghp_exampleExampleExampleExampleExample1 in the old runbook were revoked; delete them anyway.

## Notes from the incident channel

The scanner was blocked 93.184.216.34. Billing retried card 5555 5555 5555 4444 12/27, and
the customer asked for a call on +44 20 7946 0958 24 hours later.

The old deploy script held these, all revoked:

```shell
export AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY
curl -H "Authorization: Bearer s3cr3tOpaqueTokenValue0123456789abcd" https://api.example.com
export OPENAI_API_KEY=sk-proj-exampleExampleExampleExample0123
```

```yaml
database:
  password: Sup3rS3cretValue!
  replica_password: ${REPLICA_PASSWORD}
  admin_password: <set-in-vault>
```
