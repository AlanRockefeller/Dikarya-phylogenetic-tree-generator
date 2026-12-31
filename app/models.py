import hmac
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Dict, Any, Optional
from datetime import datetime
from flask import current_app
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy.ext.mutable import MutableDict, MutableList

from app.extensions import db, login_manager


def _session_auth_hash(password_hash: str) -> str:
    """Derive the session token that binds a cookie to the current password.

    Remember cookies are long-lived, so changing the password has to be able to
    revoke them. Deriving the token from the stored password hash gives that
    for free: rotating the password rotates this value and every outstanding
    cookie for the account stops authenticating.
    """
    secret = current_app.config.get("SECRET_KEY") or ""
    if isinstance(secret, str):
        secret = secret.encode("utf-8")
    return hmac.new(
        secret,
        b"dikarya.session:" + (password_hash or "").encode("utf-8"),
        sha256,
    ).hexdigest()[:32]


@login_manager.user_loader
def load_user(user_id):
    identifier, separator, token = str(user_id or "").partition(".")
    if not identifier.isdigit():
        return None
    user = User.query.get(int(identifier))
    if user is None:
        return None
    # Reject cookies minted before session tokens existed, and any cookie whose
    # token no longer matches the account's current password hash.
    if not separator or not hmac.compare_digest(token, _session_auth_hash(user.password_hash)):
        return None
    return user

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    is_admin = db.Column(db.Boolean, nullable=False, default=False, server_default="false")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def get_id(self):
        return f"{self.id}.{_session_auth_hash(self.password_hash)}"

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

class Job(db.Model):
    id = db.Column(db.String(64), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    status = db.Column(db.String(32), nullable=False, default="queued")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # onupdate is what makes this differ from created_at. Without it the column
    # was set once at insert and never moved again, so every job looked like it
    # had not been touched since submission.
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    job_dir = db.Column(db.String(512), nullable=False)
    input_type = db.Column(db.String(64), nullable=False)
    # MutableDict, not a bare db.JSON: several worker paths read `db_job.metrics`,
    # mutate the dict in place and assign the *same object* back. SQLAlchemy
    # compares the new value against the committed one, finds them equal (they
    # are the same object), records no history and emits no UPDATE -- so those
    # metrics were silently lost. Tracking mutation fixes it without touching
    # the PostgreSQL column, which stays plain JSON.
    metrics = db.Column(MutableDict.as_mutable(db.JSON), default=dict)
    # Owner-set lock: Clear All skips a protected job and the v1 API refuses
    # to delete it until it is unprotected.
    protected = db.Column(db.Boolean, nullable=False, default=False,
                          server_default=db.false())
    # Set by Clear All. The row and files are kept for
    # JOB_DELETE_GRACE_DAYS so the owner can restore them; check_job_access
    # treats a deleted job as missing, and `flask purge-deleted-jobs` removes
    # it for good once the grace period is over.
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    # What a person named the tree. Never written automatically: a tree with no
    # title shows auto_title, which the worker and the tree-edit endpoints keep
    # current (job_title_service). Clearing `title` brings auto_title back.
    title = db.Column(db.String(200), nullable=True)
    auto_title = db.Column(db.String(200), nullable=True)
    # The number in the job's MycoMap result URL, for GET /api/v1/mycomap/trees.
    # A BLAST id and a sequence id are different things with overlapping
    # numbers: never store or match one as the other. Set by
    # mycomap_tree_lookup_service.set_mycomap_ids() when a tree completes.
    mycomap_blast_id = db.Column(db.BigInteger, nullable=True, index=True)
    mycomap_sequence_id = db.Column(db.BigInteger, nullable=True, index=True)

    user = db.relationship("User", backref=db.backref("jobs", lazy=True))

    @property
    def display_title(self):
        return self.title or self.auto_title


class JobName(db.Model):
    """A custom URL (/job/<name>) a tree holds or once held.

    The row with retired_at NULL is the tree's current name; every retired row
    stays forever as a redirect, and name_key (lower-cased) is unique across
    all rows, so a name once used is never handed to another tree. No foreign
    key to job on purpose: a purged job's names must stay reserved. See
    app/services/job_name_service.py.
    """
    __tablename__ = 'job_name'
    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(db.String(64), nullable=False, index=True)
    name = db.Column(db.String(80), nullable=False)
    name_key = db.Column(db.String(80), nullable=False, unique=True, index=True)
    claimed_by = db.Column(db.Integer, nullable=True, index=True)
    claimed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    retired_at = db.Column(db.DateTime, nullable=True)
    retired_by = db.Column(db.Integer, nullable=True, index=True)
    # "changed" (replaced by a new name) or "removed" (owner pressed Remove URL).
    retired_reason = db.Column(db.String(16), nullable=True)

class ApiToken(db.Model):
    """A revocable, scoped bearer token tied to a User.

    The plaintext secret is never stored; only its SHA-256 hash is kept. The token
    `prefix` (first 12 chars of the secret) is stored separately so the UI
    can show users which token is which without exposing the secret again
    after creation.
    """
    __tablename__ = 'api_token'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    name = db.Column(db.String(80), nullable=False)
    token_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    token_prefix = db.Column(db.String(20), nullable=False)
    # JSON list of scope strings, e.g. ["jobs:read","jobs:write","tools:read","account:read"]
    scopes = db.Column(MutableList.as_mutable(db.JSON), nullable=False, default=list)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    last_used_at = db.Column(db.DateTime, nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship('User', backref=db.backref('api_tokens', lazy=True, cascade='all, delete-orphan'))

    @property
    def is_active(self):
        return self.revoked_at is None

    def has_scope(self, scope):
        return scope in (self.scopes or [])


class WhatsNewEntry(db.Model):
    __tablename__ = 'whats_new_entry'
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(255), nullable=False)
    body = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(64), nullable=False, default='update')
    published_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class WhatsNewView(db.Model):
    """Last time a *signed-in* user opened the What's New page.

    Anonymous visitors are tracked in their own session cookie instead (see
    `main.whats_new`), so nothing writes `ip_address` any more. The column and
    the rows already written to it are left alone: they are harmless, and
    dropping a column is not something to do on the way past.
    """
    __tablename__ = 'whats_new_view'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True, unique=True)
    # Legacy: written only by versions before anonymous state moved to the session.
    ip_address = db.Column(db.String(45), nullable=True, unique=True)
    last_viewed_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    user = db.relationship('User', backref=db.backref('whats_new_view', uselist=False))


class TodoSuggestion(db.Model):
    __tablename__ = 'todo_suggestion'
    __table_args__ = (
        db.CheckConstraint("status in ('open', 'done')", name='ck_todo_suggestion_status'),
    )
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(60), nullable=False)
    suggestion = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(16), nullable=False, default='open', index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    completed_at = db.Column(db.DateTime, nullable=True)
    completed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    # Public explanation written by the admin when marking the suggestion done
    # (what was built, where to find it). Kept on reopen so re-marking prefills it.
    completion_note = db.Column(db.Text, nullable=True)

    completed_by = db.relationship('User', backref=db.backref('completed_todo_suggestions', lazy=True))


class InatUserCredential(db.Model):
    """A Dikarya user's own iNaturalist OAuth grant (Voucher Sync).

    Secrets are Fernet-encrypted by app/services/inat_user_credential_service.py;
    never read ``*_enc`` columns directly.
    """
    __tablename__ = 'inat_user_credential'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'),
                        nullable=False, unique=True)
    access_token_enc = db.Column(db.Text, nullable=False)
    jwt_enc = db.Column(db.Text, nullable=True)
    jwt_created_at = db.Column(db.Integer, nullable=True)
    inat_login = db.Column(db.String(64), nullable=True)
    inat_user_id = db.Column(db.Integer, nullable=True)
    scope = db.Column(db.String(64), nullable=False, default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    user = db.relationship('User', backref=db.backref('inat_credential', uselist=False,
                                                      cascade='all, delete-orphan'))


class VoucherSyncRun(db.Model):
    """One Voucher Sync scan or apply run.

    Deliberately separate from ``Job``: that table is the phylogenetics
    pipeline (job_dir, /user/jobs, SSE, reconcile). A run's live progress is
    in Redis while it executes; ``rows``/``summary`` are persisted here when
    it finishes so Apply can reuse the server-held preview.
    """
    __tablename__ = 'voucher_sync_run'
    __table_args__ = (
        db.CheckConstraint("kind in ('scan', 'apply')", name='ck_voucher_sync_run_kind'),
        db.CheckConstraint(
            "status in ('queued', 'running', 'completed', 'cancelled', 'paused', 'failed')",
            name='ck_voucher_sync_run_status'),
        db.Index('ix_voucher_sync_run_user_created', 'user_id', 'created_at'),
    )
    id = db.Column(db.String(64), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    kind = db.Column(db.String(16), nullable=False, default='scan')
    status = db.Column(db.String(16), nullable=False, default='queued')
    # Mutable-tracked for the same reason Job.metrics is: the apply worker reads
    # a run's rows, edits them and writes them back, and a plain db.JSON column
    # compares the new value against the committed one, finds the same object and
    # emits no UPDATE. The PostgreSQL column stays plain JSON, so no migration.
    params = db.Column(MutableDict.as_mutable(db.JSON), nullable=False, default=dict)
    progress_done = db.Column(db.Integer, nullable=False, default=0)
    progress_total = db.Column(db.Integer, nullable=True)
    rows = db.Column(MutableList.as_mutable(db.JSON), nullable=True)
    summary = db.Column(MutableDict.as_mutable(db.JSON), nullable=True)
    error = db.Column(db.Text, nullable=True)
    parent_run_id = db.Column(db.String(64), db.ForeignKey('voucher_sync_run.id', ondelete='SET NULL'),
                              nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)

    # The FK is ON DELETE CASCADE and user_id is NOT NULL: without passive_deletes
    # an ORM delete of a User would first try to null user_id and fail.
    user = db.relationship('User', backref=db.backref('voucher_sync_runs', lazy=True,
                                                      cascade='all, delete-orphan',
                                                      passive_deletes=True))

    ACTIVE_STATUSES = ('queued', 'running')
    # A paused scan is not active -- the page stops polling it -- but its rows
    # and params are intact, so it can be continued rather than rescanned.
    RESUMABLE_STATUSES = ('paused',)

    @property
    def is_partial(self) -> bool:
        """True when the run covered fewer observations than it found."""
        return bool(self.progress_total and (self.progress_done or 0) < self.progress_total)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "params": self.params or {},
            "progress_done": self.progress_done or 0,
            "progress_total": self.progress_total,
            "summary": self.summary,
            "error": self.error,
            "parent_run_id": self.parent_run_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


@dataclass
class AlignmentParams:
    method: str  # "mafft", "muscle", "clustalo", "iqtree_builtin", "default"
    # Reverse-complement sequences the aligner finds are backwards. MAFFT does
    # this natively (--adjustdirectionaccurately); MUSCLE, Clustal Omega and
    # IQ-TREE have no equivalent, so for those a short MAFFT pass runs first
    # purely to decide direction. First-class rather than smuggled through
    # `advanced_options`, for the same reason as
    # TrimmingParams.trim_terminal_overhangs: the worker and recompute paths
    # must model it identically.
    fix_orientation: bool = True
    advanced_options: Dict[str, Any] = field(default_factory=dict)

@dataclass
class TrimmingParams:
    method: str  # "none", "trimal", "bmge"
    # Trim ragged terminal alignment columns before tree building. First-class
    # so both the worker and recompute paths model it the same way instead of
    # smuggling it through `options`.
    trim_terminal_overhangs: bool = True
    options: Dict[str, Any] = field(default_factory=dict)

@dataclass
class TreeBuilderParams:
    method: str            # "nj", "raxml", "iqtree", "mrbayes", "fasttree"
    model: str = "GTR+G"   # default model for ML
    bootstrap: int = 1000   # ML bootstrap replicates (Ignored for new RAxML workflow in favor of bootstrap_cap/p)
    # MrBayes defaults. mcmc_generations is a *maximum* whenever
    # mcmc_stop_early is on: MrBayes ends the run as soon as the independent
    # runs agree on split frequencies to within DEFAULT_MCMC_STOPVAL.
    mcmc_generations: int = 20000000
    mcmc_nruns: int = 2
    mcmc_nchains: int = 4
    mcmc_burnin_fraction: float = 0.25
    # MrBayes-only convergence stop rule. Deliberately separate from
    # `early_stopping` below, which is RAxML's unrelated bootstrap-convergence
    # test. Requires mcmc_nruns >= 2; with a single run there are no split
    # frequencies to compare and no stop rule is emitted.
    mcmc_stop_early: bool = True
    threads: Optional[int] = None   # autodetect if None

    # IQ-TREE SH-aLRT replicates (-alrt). 0/None disables it. When enabled,
    # IQ-TREE writes dual "SH-aLRT/UFBoot" node labels into its .treefile.
    alrt_replicates: Optional[int] = None
    
    # New RAxML-NG specific fields
    run_preset: str = "fast_good"          # fast_good, standard, publication, maximum
    bootstrap_preset: str = "standard"     # standard, publication, maximum
    bootstrap_cap: Optional[int] = None    # User override for caps
    # AutoMRE convergence cutoff (--bs-cutoff). None means
    # raxml_validator.DEFAULT_BOOTSTRAP_CUTOFF; a recompute of a job stored
    # without one passes LEGACY_BOOTSTRAP_CUTOFF, the 0.03 it actually ran with.
    bootstrap_cutoff: Optional[float] = None
    enable_bootstrap: bool = True          # New explicit toggle
    start_tree_override: Optional[str] = None
    moose_enabled: bool = False
    early_stopping: bool = False
    seed: Optional[int] = None
    outgroup: Optional[str] = None
    
    advanced_options: Dict[str, Any] = field(default_factory=dict)

@dataclass
class JobParams:
    input_type: str
    notes: str = ""
    sequence: str = ""
    accessions: list = field(default_factory=list)
    alignment_params: Optional[AlignmentParams] = None
    trimming_params: Optional[TrimmingParams] = None
    tree_builder_params: Optional[TreeBuilderParams] = None
    allow_recompute: bool = True
    validation_warnings: list = field(default_factory=list)
