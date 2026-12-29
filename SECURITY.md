# Security Policy

Please do not disclose suspected vulnerabilities in a public issue.

Use GitHub's private vulnerability reporting feature for this repository. Do
not include credentials, personal information, or production data in a report.

Only the latest revision of the public repository is supported.

Keep signing material, broker credentials, cookies, passwords, intent files,
raw logs and personal or account data out of version control. Revoke exposed
credentials and invalidate affected sessions before investigating an incident.
Use owner-only file permissions and a dedicated deployment user. Treat
generated dashboard state and outgoing email links as potentially sensitive.
Review exactly what a visitor can see before exposing a deployment.

Keep demo and live credentials separate. Disable both live switches unless
the deployment has been reviewed for real order management. The offline
test suite requires no service credentials. See OPERATIONS.md for deployment
checks and recovery procedures.
