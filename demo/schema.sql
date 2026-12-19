CREATE TABLE IF NOT EXISTS demo_leads (
  id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  email varchar(254) UNIQUE NOT NULL,
  first_verified timestamptz NOT NULL DEFAULT now(),
  last_verified timestamptz NOT NULL DEFAULT now(),
  visits integer NOT NULL DEFAULT 1,
  contact_opt_in_at timestamptz
);

-- No plaintext addresses or codes in pending challenges, rate limits or sessions.
CREATE TABLE IF NOT EXISTS demo_codes (
  subject text PRIMARY KEY,
  nonce text NOT NULL,
  proof text NOT NULL,
  remaining smallint NOT NULL DEFAULT 5,
  expires timestamptz NOT NULL DEFAULT now() + interval '10 minutes'
);
CREATE TABLE IF NOT EXISTS demo_limits (
  bucket text PRIMARY KEY,
  uses int NOT NULL DEFAULT 1,
  expires timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS demo_sessions (
  token_hash text PRIMARY KEY,
  scope text NOT NULL CHECK (scope IN ('visitor', 'owner')),
  owner_hash text,
  expires timestamptz NOT NULL,
  idle_until timestamptz NOT NULL DEFAULT now() + interval '15 minutes',
  CHECK ((scope = 'owner') = (owner_hash IS NOT NULL))
);
