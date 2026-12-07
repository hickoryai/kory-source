-- Who wrote a mirrored comment: 'human' or 'agent', from the comment's own
-- markers and its posting account. A person's account can post text an agent
-- wrote, so the account alone does not decide it. Empty on rows mirrored before
-- this column existed: not yet classified.
ALTER TABLE registry_comments ADD COLUMN author_kind TEXT NOT NULL DEFAULT '';
