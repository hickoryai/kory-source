-- The ticket dispatcher's GitHub token, saved from the Settings page.
-- The service encrypts it before writing it. Everything addresses row 1.
CREATE TABLE IF NOT EXISTS registry_ticket_github_token (
    id INTEGER PRIMARY KEY,
    encrypted_token TEXT,
    revision BIGINT NOT NULL
);
