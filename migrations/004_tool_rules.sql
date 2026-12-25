-- Rules on arguments, see guard/rules.py. NULL: a write tool that returns untrusted text, no further rules.
ALTER TABLE tool_policy ADD COLUMN rules text;
