# Payments Incident Runbook

Owner: Payments SRE. Use this runbook when payment processing alerts fire.

## Severity levels

SEV1 means customers cannot pay at all; page the on-call engineer and the incident commander
immediately. SEV2 means degraded payments (elevated errors or latency); page on-call within
15 minutes. SEV3 issues are handled during business hours.

## Error PAY-5021

PAY-5021 means the card processor rejected our TLS client certificate. It usually happens
after a certificate rotation. Fix: re-deploy the payments gateway so it loads the new
certificate from the secrets manager, then confirm the error rate drops below 0.5 percent.

## Error PAY-4408

PAY-4408 is a processor timeout. Check the processor status page first. If more than
2 percent of requests time out for 10 minutes, fail over to the secondary processor.

## Post-incident review

Every SEV1 and SEV2 needs a blameless post-incident review within 5 business days, with
action items tracked in the reliability backlog.
