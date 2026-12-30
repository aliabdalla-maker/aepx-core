-- One-time, short-lived nonce records for Google Identity Services ID-token replay protection.
-- Only a SHA-256 digest is stored; the raw nonce is held in a host-only HttpOnly callback cookie.
CREATE TABLE aav.oidc_nonces (
  nonce_hash  text PRIMARY KEY CHECK (length(nonce_hash) = 64),
  expires_at  timestamptz NOT NULL,
  consumed_at timestamptz,
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX oidc_nonces_expiry_idx ON aav.oidc_nonces (expires_at);
GRANT SELECT, INSERT, UPDATE, DELETE ON aav.oidc_nonces TO aav_app;
