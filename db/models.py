from datetime import datetime

from sqlalchemy import JSON, BigInteger, Boolean, Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, true
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship

Base = declarative_base()

class CodeFile(Base):
  __tablename__ = 'code_files'
  id = Column(Integer, primary_key=True)
  file_path = Column(String, nullable=False, unique=True)
  content = Column(Text, nullable=False)
  language = Column(String)
  last_updated = Column(DateTime)


class Commit(Base):
  __tablename__ = 'commits'
  id = Column(Integer, primary_key=True)
  hash = Column(String, nullable=False, unique=True)
  message = Column(Text)
  author = Column(String)
  date = Column(DateTime)


class FileCommit(Base):
  __tablename__ = 'file_commits'
  __table_args__ = (UniqueConstraint('file_id', 'commit_id', name='uq_file_commit'),)
  id = Column(Integer, primary_key=True)
  file_id = Column(Integer, ForeignKey('code_files.id'))
  commit_id = Column(Integer, ForeignKey('commits.id'))
  diff_text = Column(Text)
  file = relationship('CodeFile')
  commit = relationship('Commit')


class Review(Base):
  """The latest generated review for one file change. At most one per file_commit."""
  __tablename__ = 'reviews'
  id = Column(Integer, primary_key=True)
  file_commit_id = Column(Integer, ForeignKey('file_commits.id'), nullable=False, unique=True)
  # Hash of everything sent to the model. A different hash means the stored
  # review is stale (diff, context, prompt or model changed).
  input_hash = Column(String, nullable=False)
  model = Column(String)
  review_text = Column(Text, nullable=False)
  created_at = Column(DateTime, default=datetime.now)
  file_commit = relationship('FileCommit')


class Changeset(Base):
  """A set of file diffs submitted through the API for review."""
  __tablename__ = 'changesets'
  id = Column(Integer, primary_key=True)
  title = Column(String)
  author = Column(String)  # email of the person who wrote the change (not the API key owner)
  commit_message = Column(Text)
  # pending -> running -> completed | partial | failed
  status = Column(String, nullable=False, default='pending', index=True)
  error = Column(Text)  # set when the whole run failed or was interrupted
  # Which API key submitted it. Only that key can read it. Null for rows created
  # before authentication existed, which no key can see.
  api_key_id = Column(Integer, ForeignKey('api_keys.id'), index=True)
  created_at = Column(DateTime, default=datetime.now)
  completed_at = Column(DateTime)
  files = relationship('ChangesetFile', back_populates='changeset',
                       cascade='all, delete-orphan', order_by='ChangesetFile.id')


class ChangesetFile(Base):
  __tablename__ = 'changeset_files'
  id = Column(Integer, primary_key=True)
  changeset_id = Column(Integer, ForeignKey('changesets.id'), nullable=False, index=True)
  path = Column(String, nullable=False)
  diff_text = Column(Text, nullable=False)
  # pending -> completed | failed | skipped
  status = Column(String, nullable=False, default='pending')
  # For an incremental review diff_text holds only the changes since the last
  # reviewed commit. This is the file's diff in the whole pull request, which is
  # what decides where a comment may be placed. Null for a full review.
  pr_diff_text = Column(Text)
  instructions = Column(Text)  # the repository's own guidance for reviewing this file (.ai-review.yaml)
  review_text = Column(Text)  # the whole review as Markdown
  summary = Column(Text)  # the review's summary on its own
  error = Column(Text)  # failure or skip reason
  changeset = relationship('Changeset', back_populates='files')
  findings = relationship('ReviewFinding', back_populates='file',
                          cascade='all, delete-orphan', order_by='ReviewFinding.id')


class ReviewFinding(Base):
  """One issue a review found in a submitted file, tied to a line where possible."""
  __tablename__ = 'review_findings'
  id = Column(Integer, primary_key=True)
  changeset_file_id = Column(Integer, ForeignKey('changeset_files.id'), nullable=False, index=True)
  # Line numbers in the new version of the file. Null line = about the file as a whole.
  line = Column(Integer)
  end_line = Column(Integer)  # last line of a multi-line range
  severity = Column(String, nullable=False)  # critical | major | minor | nit
  category = Column(String, nullable=False)
  title = Column(String, nullable=False)
  body = Column(Text, nullable=False, default='')
  suggestion = Column(Text)  # replacement code for line..end_line
  # Identifies "the same finding" across reviews of one pull request, so it
  # isn't posted twice (see core/structured_review.fingerprint).
  fingerprint = Column(String, index=True)
  file = relationship('ChangesetFile', back_populates='findings')


class ApiKey(Base):
  """A credential for the API. Only a hash of the key is stored, never the key."""
  __tablename__ = 'api_keys'
  id = Column(Integer, primary_key=True)
  name = Column(String, nullable=False)
  key_hash = Column(String, nullable=False, unique=True)
  prefix = Column(String)  # first characters of the key, to recognise it in listings
  created_at = Column(DateTime, default=datetime.now)
  last_used_at = Column(DateTime)
  revoked_at = Column(DateTime)


class Job(Base):
  """A queued review. Workers claim jobs under a time-limited lease (UTC times)."""
  __tablename__ = 'jobs'
  id = Column(Integer, primary_key=True)
  # What the job does: 'review' (a changeset) or 'chat' (answering a comment on a pull request).
  kind = Column(String, nullable=False, default='review', server_default='review')
  changeset_id = Column(Integer, ForeignKey('changesets.id'), unique=True)  # set for a review job
  chat_request_id = Column(Integer, ForeignKey('chat_requests.id'), unique=True)  # set for a chat job
  # queued -> running -> done | failed. A running job whose lease expires is
  # picked up again (its worker crashed), until max_attempts is reached.
  status = Column(String, nullable=False, default='queued', index=True)
  attempts = Column(Integer, nullable=False, default=0)
  max_attempts = Column(Integer, nullable=False, default=3)
  locked_by = Column(String)
  lease_expires_at = Column(DateTime)
  run_after = Column(DateTime)  # don't start before this (retry backoff)
  last_error = Column(Text)
  created_at = Column(DateTime)
  finished_at = Column(DateTime)


class WebhookEvent(Base):
  """A GitHub webhook delivery that asked for a review. Only extracted fields are kept, not the payload."""
  __tablename__ = 'webhook_events'
  id = Column(Integer, primary_key=True)
  # GitHub's X-GitHub-Delivery id. A redelivery of the same event carries the same id.
  delivery_id = Column(String, nullable=False, unique=True)
  event = Column(String, nullable=False)  # e.g. pull_request
  action = Column(String)  # e.g. opened, synchronize
  repo = Column(String, nullable=False, index=True)  # owner/name
  pr_number = Column(Integer)
  head_sha = Column(String)
  # Set when only the changes since an earlier reviewed commit were reviewed. Null for a full review.
  base_sha = Column(String)
  pr_title = Column(String)
  sender = Column(String)  # GitHub login of whoever triggered the event
  # received (queued) -> fetched (the files were downloaded) | failed. The review
  # itself is tracked on the changeset.
  status = Column(String, nullable=False, default='received', index=True)
  error = Column(Text)
  notes = Column(Text)  # for example, files that could not be reviewed
  changeset_id = Column(Integer, ForeignKey('changesets.id'), index=True)
  api_key_id = Column(Integer, ForeignKey('api_keys.id'), index=True)
  # The GitHub App installation the delivery came from. Null for a webhook set
  # up on a single repository (reviewed with GITHUB_TOKEN instead).
  installation_id = Column(Integer, ForeignKey('github_installations.id'), index=True)
  # The repository the pull request belongs to (GitHub App deliveries only). The
  # dashboard finds a user's reviews through this.
  repository_id = Column(Integer, ForeignKey('repositories.id'), index=True)
  received_at = Column(DateTime)
  # Posting the review back to the pull request (GitHub App installations only):
  # null (not posted yet) -> posted | failed | skipped. review_error holds the
  # reason, or a note about a part that could not be done.
  # The lowest severity that is posted, from the repository's .ai-review.yaml. Null means everything.
  min_severity = Column(String)
  review_status = Column(String)
  review_error = Column(Text)
  github_review_id = Column(BigInteger)
  review_url = Column(String)
  check_run_id = Column(BigInteger)
  posted_at = Column(DateTime)
  installation = relationship('GitHubInstallation')


class GitHubInstallation(Base):
  """One account (user or organization) that installed the GitHub App."""
  __tablename__ = 'github_installations'
  id = Column(Integer, primary_key=True)
  installation_id = Column(BigInteger, nullable=False, unique=True)  # GitHub's id
  account_login = Column(String, nullable=False)
  account_type = Column(String)  # User | Organization
  status = Column(String, nullable=False, default='active')  # active | suspended | deleted
  # The API key that can read this installation's reviews. Null until linked
  # (python main.py github link). The reviews still run.
  api_key_id = Column(Integer, ForeignKey('api_keys.id'), index=True)
  created_at = Column(DateTime, default=datetime.now)
  updated_at = Column(DateTime, default=datetime.now)
  repositories = relationship('Repository', back_populates='installation',
                              cascade='all, delete-orphan', order_by='Repository.full_name')


class Repository(Base):
  """A repository an installation gave the App access to."""
  __tablename__ = 'repositories'
  id = Column(Integer, primary_key=True)
  installation_id = Column(Integer, ForeignKey('github_installations.id'), nullable=False, index=True)
  github_id = Column(BigInteger, nullable=False, unique=True)  # stays the same when a repository is renamed
  full_name = Column(String, nullable=False, index=True)  # owner/name
  private = Column(Boolean)
  removed_at = Column(DateTime)  # set when access was taken away
  # Turned off in the dashboard: pull requests are then not reviewed.
  auto_review = Column(Boolean, nullable=False, default=True, server_default=true())
  created_at = Column(DateTime, default=datetime.now)
  installation = relationship('GitHubInstallation', back_populates='repositories')


class User(Base):
  """A person who signed in to the dashboard with GitHub."""
  __tablename__ = 'users'
  id = Column(Integer, primary_key=True)
  github_id = Column(BigInteger, nullable=False, unique=True)  # stays the same when the login changes
  login = Column(String, nullable=False)
  name = Column(String)
  avatar_url = Column(String)
  # [{"id", "login", "avatar_url"}] as of the last sign-in: where they could install the App.
  organizations = Column(JSON)
  created_at = Column(DateTime, default=datetime.now)
  last_login_at = Column(DateTime)


class UserSession(Base):
  """A dashboard sign-in. Only a hash of the session token is stored (UTC times)."""
  __tablename__ = 'user_sessions'
  id = Column(Integer, primary_key=True)
  user_id = Column(Integer, ForeignKey('users.id'), nullable=False, index=True)
  token_hash = Column(String, nullable=False, unique=True)
  created_at = Column(DateTime, nullable=False)
  expires_at = Column(DateTime, nullable=False)
  last_used_at = Column(DateTime)
  revoked_at = Column(DateTime)


class RepositoryAccess(Base):
  """A repository a user could open on GitHub when they last signed in.

  This is the boundary between tenants: the dashboard shows a user only the
  repositories listed here.
  """
  __tablename__ = 'repository_access'
  __table_args__ = (UniqueConstraint('user_id', 'repository_id', name='uq_repository_access'),)
  id = Column(Integer, primary_key=True)
  user_id = Column(Integer, ForeignKey('users.id'), nullable=False, index=True)
  repository_id = Column(Integer, ForeignKey('repositories.id'), nullable=False, index=True)
  admin = Column(Boolean, nullable=False, default=False)  # GitHub's admin permission on the repository


class ChatRequest(Base):
  """A comment on a pull request that the bot may need to answer. Only extracted fields are kept."""
  __tablename__ = 'chat_requests'
  __table_args__ = (UniqueConstraint('kind', 'comment_id', name='uq_chat_request_comment'),)
  id = Column(Integer, primary_key=True)
  delivery_id = Column(String, nullable=False, unique=True)
  kind = Column(String, nullable=False)  # issue_comment (the conversation) | review_comment (a line thread)
  installation_id = Column(Integer, ForeignKey('github_installations.id'), nullable=False, index=True)
  repository_id = Column(Integer, ForeignKey('repositories.id'), index=True)
  repo = Column(String, nullable=False)  # owner/name
  pr_number = Column(Integer, nullable=False)
  comment_id = Column(BigInteger, nullable=False)  # GitHub's id of the comment
  in_reply_to_id = Column(BigInteger)  # a review comment that answers another: the thread's first comment
  author = Column(String, nullable=False)  # GitHub login of the commenter
  author_association = Column(String)  # OWNER, MEMBER, COLLABORATOR, CONTRIBUTOR, NONE, ...
  is_pr_author = Column(Boolean, nullable=False, default=False)
  mentioned = Column(Boolean, nullable=False, default=False)  # the comment names the bot
  body = Column(Text, nullable=False)
  path = Column(String)  # review comments: the file, and the lines the thread is on
  line = Column(Integer)
  diff_hunk = Column(Text)
  # queued -> answered | ignored | failed. `outcome` says what was done, or why not.
  status = Column(String, nullable=False, default='queued', index=True)
  command = Column(String)
  outcome = Column(Text)
  reply_comment_id = Column(BigInteger)
  created_at = Column(DateTime)
  finished_at = Column(DateTime)
  installation = relationship('GitHubInstallation')


class RepositoryPreference(Base):
  """Something the maintainers asked the bot to keep in mind for a repository ("@bot remember ...")."""
  __tablename__ = 'repository_preferences'
  id = Column(Integer, primary_key=True)
  repository_id = Column(Integer, ForeignKey('repositories.id'), nullable=False, index=True)
  text = Column(String, nullable=False)
  created_by = Column(String, nullable=False)  # GitHub login
  source_comment_id = Column(BigInteger)
  created_at = Column(DateTime)
  removed_at = Column(DateTime)


class PausedPullRequest(Base):
  """A pull request whose automatic reviews were paused ("@bot pause")."""
  __tablename__ = 'paused_pull_requests'
  __table_args__ = (UniqueConstraint('repository_id', 'pr_number', name='uq_paused_pull_request'),)
  id = Column(Integer, primary_key=True)
  repository_id = Column(Integer, ForeignKey('repositories.id'), nullable=False, index=True)
  pr_number = Column(Integer, nullable=False)
  paused_by = Column(String, nullable=False)
  created_at = Column(DateTime)
