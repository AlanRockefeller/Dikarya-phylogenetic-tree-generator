/**
 * Job Status Dashboard - Real-time SSE Client
 * 
 * Connects to the SSE endpoint and updates the UI in real-time.
 * Uses stable step keys: input, blast, align, trim, tree, post
 * States: queued, running, done, skipped, failed
 */

class JobStatusClient {
    // Upper bound on retained terminal rows (see _trimTerminal).
    static MAX_LOG_LINES = 2000;

    // Alan 9/7/26 - Fallback interval for /downloads/available, not the primary
    // signal. Downloads appear as pipeline steps finish, and every one of those
    // arrives over SSE, so handleStepDone() refreshes immediately and this poll
    // only has to cover a missed event. It used to be 5s unconditionally: one
    // browser watching two RAxML runs made 2,543 requests to that endpoint in
    // four hours -- 37.7% of all application requests that evening.
    static DOWNLOADS_POLL_MS = 30000;

    // Alan 8/23/26 - The only stream values that may become a CSS class. 'cmd' is
    // what publish_command() emits and is what makes the "$ mafft ..." lines green;
    // whitelisting rather than passing event.stream through keeps a hostile value
    // from turning into an arbitrary class.
    static LOG_STREAM_CLASSES = new Set(['stdout', 'stderr', 'cmd']);

    constructor(jobId) {
        this.jobId = jobId;
        // The tree's canonical page (/job/<name> or /job/<id>), rendered by the
        // server; a finished job opens its tree there. /view is the fallback
        // because it redirects to that page and works for a page served before
        // data-tree-url existed.
        this.treeUrl = document.getElementById('job-status-container')?.dataset.treeUrl
            || `/job/${jobId}/view`;
        this.eventSource = null;
        this.autoscroll = true;
        this.startTime = null;
        this.elapsedTimer = null;
        this.lastStatus = null;
        this.isRedirecting = false;

        // Alan 8/31/26 - Activity Feed bookkeeping. Every line is filed under a
        // stable key so a snapshot (sent on first connect AND on every SSE
        // reconnect) can top up the feed instead of clearing it: the old code
        // wiped the feed and rebuilt it from job.meta, silently dropping every
        // message that meta does not record -- MycoMap progress, NCBI waits,
        // "posted to iNaturalist" -- each time a stream was cut and retried.
        this._feedItems = new Map();
        this._stepStarts = {};
        this._stepLabels = {};
        this._liveEntry = null;
        this._lastActivityAt = null;
        this._feedTicker = null;

        // DOM elements
        this.elements = {
            connectionIndicator: document.getElementById('connection-indicator'),
            connectionText: document.getElementById('connection-text'),
            statusBadge: document.getElementById('job-status-badge'),
            elapsedTime: document.getElementById('elapsed-time'),
            queuePosition: document.getElementById('queue-position'),
            currentStepCard: document.getElementById('current-step-card'),
            currentStepName: document.getElementById('current-step-name'),
            currentStepDetail: document.getElementById('current-step-detail'),
            // Alan 12/31/26 - One line, replaced in place, saying what the running tool is doing.
            currentStepProgress: document.getElementById('current-step-progress'),
            currentStepTime: document.getElementById('current-step-time'),
            overviewFeed: document.getElementById('overview-feed'),
            terminalContent: document.getElementById('terminal-content'),
            viewTreeBtn: document.getElementById('view-tree-btn'),
            // Alan 11/18/26 - Second View button, inside the current-step card at the top of the page.
            viewTreeTopBtn: document.getElementById('view-tree-top-btn'),
            errorPanel: document.getElementById('error-panel'),
        };

        // Step timeline elements
        this.stepElements = {
            input: document.getElementById('step-input'),
            orient: document.getElementById('step-orient'),
            blast: document.getElementById('step-blast'),
            align: document.getElementById('step-align'),
            its: document.getElementById('step-its'),
            trim: document.getElementById('step-trim'),
            tree: document.getElementById('step-tree'),
            post: document.getElementById('step-post'),
        };

        // Step icons
        this.stepIcons = {
            queued: '○',
            running: '●',
            done: '✓',
            skipped: '○',
            failed: '✗',
        };

        // Bind methods
        this.handleSnapshot = this.handleSnapshot.bind(this);
        this.handleEvent = this.handleEvent.bind(this);
        this.updateElapsedTime = this.updateElapsedTime.bind(this);
    }

    connect() {
        this._downloadsStopped = false;
        this._bindDownloadsVisibility();
        this.refreshDownloads();
        // Alan 8/23/26 - Never leave a second stream open: each one holds a server
        // request slot, and the pageshow reconnect below can call this again.
        if (this.eventSource) {
            this.eventSource.close();
            this.eventSource = null;
        }
        const url = `/api/job/${this.jobId}/events`;
        this.eventSource = new EventSource(url);

        // Named event: snapshot
        this.eventSource.addEventListener('snapshot', (e) => {
            try {
                const data = JSON.parse(e.data);
                this.handleSnapshot(data);
            } catch (err) {
                console.error('Failed to parse snapshot:', err);
                window.reportClientError?.('job_status.snapshot_parse', err);
            }
        });

        // Default event: all other messages
        this.eventSource.onmessage = (e) => {
            try {
                const data = JSON.parse(e.data);
                this.handleEvent(data);
            } catch (err) {
                console.error('Failed to parse event:', err);
                window.reportClientError?.('job_status.event_parse', err);
            }
        };

        // Named event: queue_position (sent only while queued, and only on change)
        this.eventSource.addEventListener('queue_position', (e) => {
            try {
                this.renderQueuePosition(JSON.parse(e.data));
            } catch (err) {
                console.error('Failed to parse queue position:', err);
            }
        });

        // Named event: ping (keepalive)
        this.eventSource.addEventListener('ping', () => {
            this.updateConnectionIndicator(true);
        });

        this.eventSource.onopen = () => {
            this.updateConnectionIndicator(true);
        };

        this.eventSource.onerror = () => {
            this.updateConnectionIndicator(false);
        };
    }

    disconnect() {
        this._downloadsStopped = true;
        clearTimeout(this._downloadsTimer);
        this._freezeLiveEntry();
        if (this.eventSource) {
            this.eventSource.close();
            this.eventSource = null;
        }
        if (this.elapsedTimer) {
            clearInterval(this.elapsedTimer);
            this.elapsedTimer = null;
        }
    }

    updateConnectionIndicator(connected) {
        const indicator = this.elements.connectionIndicator;
        const text = this.elements.connectionText;

        if (connected) {
            indicator.classList.remove('disconnected');
            indicator.classList.add('connected');
            text.textContent = 'Connected';
        } else {
            indicator.classList.remove('connected');
            indicator.classList.add('disconnected');
            text.textContent = 'Reconnecting...';
        }
    }

    async refreshDownloads() {
        if (this._downloadsLoading) {
            this._downloadsRefreshPending = true;
            return;
        }
        clearTimeout(this._downloadsTimer);
        this._downloadsLoading = true;
        try {
            const response = await fetch(`/api/job/${this.jobId}/downloads/available`, {
                cache: 'no-store', signal: AbortSignal.timeout(10000),
            });
            if (!response.ok) return;
            const available = await response.json();
            let added = 0;
            for (const [id, ready] of Object.entries(available)) {
                const link = document.getElementById(id);
                if (!link) continue;
                const newlyReady = ready && link.style.display === 'none';
                link.style.display = ready ? '' : 'none';
                if (newlyReady) {
                    added++;
                    if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
                        link.animate([
                            { opacity: 0, transform: 'translateY(8px)', backgroundColor: 'rgba(212,175,55,.35)' },
                            { opacity: 1, transform: 'translateY(0)', backgroundColor: 'transparent' },
                        ], { duration: 650, delay: (added - 1) * 65, easing: 'ease-out' });
                    }
                }
            }
            document.getElementById('dl-mrbayes-heading').style.display = available['dl-mrbayes'] ? '' : 'none';
            // Alan 12/17/26 - The Tree heading (Newick/NEXUS) appears once the tree exists.
            const treeHeading = document.getElementById('dl-tree-heading');
            if (treeHeading) treeHeading.style.display = available['dl-newick'] ? '' : 'none';
            const count = Object.values(available).filter(Boolean).length;
            const badge = document.getElementById('downloads-ready-count');
            badge.textContent = count ? `${count} ready` : '';
            if (added && this._downloadsInitialized) {
                document.getElementById('downloads-announcement').textContent = `${added} new download${added === 1 ? '' : 's'} ready`;
                if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
                    badge.animate([{ transform: 'scale(1)' }, { transform: 'scale(1.2)' }, { transform: 'scale(1)' }], { duration: 550 });
                }
            }
            this._downloadsInitialized = true;
        } catch (error) {
            // A transient outage leaves the last known availability intact.
        } finally {
            this._downloadsLoading = false;
            if (this._downloadsRefreshPending) {
                this._downloadsRefreshPending = false;
                this.refreshDownloads();
            } else {
                this._scheduleDownloadsPoll();
            }
        }
    }

    _scheduleDownloadsPoll() {
        clearTimeout(this._downloadsTimer);
        // A hidden tab is not watching downloads appear. Nothing is lost by
        // waiting: becoming visible refreshes immediately, and the terminal
        // paths below refresh regardless of visibility.
        if (this._downloadsStopped || document.hidden) return;
        this._downloadsTimer = setTimeout(() => this.refreshDownloads(), JobStatusClient.DOWNLOADS_POLL_MS);
    }

    _bindDownloadsVisibility() {
        if (this._downloadsVisibilityBound) return;
        this._downloadsVisibilityBound = true;
        document.addEventListener('visibilitychange', () => {
            if (document.hidden) {
                clearTimeout(this._downloadsTimer);
                return;
            }
            // Catch up on anything that became available while hidden, then
            // resume the fallback poll from here.
            if (!this._downloadsStopped) this.refreshDownloads();
        });
    }

    handleSnapshot(data) {
        console.log('Snapshot received:', data);

        const job = data.job;
        const logTails = data.log_tails;

        // Update status badge
        this.updateStatusBadge(job.status);
        this.renderQueuePosition(job.status === 'queued' ? job.queue_position : null);

        // Start elapsed timer
        // Alan 7/18/26 - Count elapsed time from enqueue so queue wait no longer displays as "--".
        const elapsedStartedAt = job.enqueued_at || job.started_at;
        // Alan 7/18/26 - Start the live counter for both queued and running jobs when the timestamp is valid.
        if (elapsedStartedAt) {
            // Alan 7/18/26 - Store the queue timestamp used by the one-second elapsed-time updater.
            // Alan 8/23/26 - A malformed timestamp yields a truthy Invalid Date, which the
            // updater would render as "NaNs"; drop it and keep the server-rendered value.
            const parsedStart = new Date(elapsedStartedAt);
            this.startTime = Number.isNaN(parsedStart.getTime()) ? null : parsedStart;
            // Alan 7/18/26 - Keep counting while a job waits for a worker as well as while its pipeline runs.
            if (job.status === 'queued' || job.status === 'running') {
                this.startElapsedTimer();
            // Alan 7/18/26 - Render a server-calculated terminal duration even when it is zero seconds.
            } else if (job.elapsed_seconds !== null && job.elapsed_seconds !== undefined) {
                this.elements.elapsedTime.textContent = this.formatDuration(job.elapsed_seconds);
            }
        }

        // Update pipeline timeline
        if (job.meta && job.meta.steps) {
            this.updateTimeline(job.meta.steps);

        }

        // Update current step
        if (job.meta && job.meta.current_step) {
            const stepInfo = job.meta.steps?.[job.meta.current_step] || {};
            this.updateCurrentStep(
                stepInfo.label || job.meta.current_step,
                stepInfo.detail || '',
                job.status
            );
        }

        // Populate logs
        this.populateLogTails(logTails);

        // Sync Overview Feed with historical steps. Entries already on screen are
        // matched by key and left alone, so this both backfills a fresh page load
        // and fills in whatever was missed while a dropped stream reconnected.

        // Alan 8/5/26 - Tell the user when a job was auto-resubmitted after a server
        // restart. Without this the job silently starts over from step one and looks
        // like it stalled or lost progress.
        if (job.interrupted_notice && !this._noticedRequeue) {
            this._noticedRequeue = true;
            this.appendOverview({
                message: job.interrupted_notice, icon: 'running', key: 'job:interrupted',
            });
        }

        // 2. Queue wait, then "Job started". The wait is measured by the server and
        // was previously computed and thrown away.
        if (job.started_at && Number.isFinite(job.queue_wait_seconds) && job.queue_wait_seconds >= 1) {
            this.appendOverview({
                message: `Waited ${this._formatDuration(job.queue_wait_seconds)} in the queue`,
                icon: 'skipped',
                // Stamped with the moment the wait ended, not with "now".
                ts: this._parseTimestamp(job.started_at),
                key: 'job:queue_wait',
            });
        }
        if (job.started_at) {
            this.appendOverview({
                message: 'Job started',
                icon: 'running',
                ts: this._parseTimestamp(job.started_at),
                key: 'job:started',
            });
        }

        // Alan 12/31/26 - The worker's own messages ("MycoMap results imported", milestones) were
        // lost on a reload. They go back in between the steps, by time, with the keys live ones get.
        const messages = [...(job.feed || [])];
        const showMessagesUntil = (ts) => {
            while (messages.length && messages[0].ts < ts) {
                const note = messages.shift();
                this.appendOverview({ ...note, key: note.key || `msg:${note.message}` });
            }
        };

        // 3. Backfill step events, in pipeline order, using the same keys the live
        // events use so nothing is shown twice.
        const stepOrder = ['input', 'orient', 'blast', 'its', 'align', 'trim', 'tree', 'post'];
        stepOrder.forEach(stepKey => {
            const step = job.meta?.steps?.[stepKey];
            if (!step) return;
            const label = step.label || stepKey;
            this._stepLabels[stepKey] = label;
            if (step.started_at) this._stepStarts[stepKey] = step.started_at * 1000;

            // Alan 12/23/26 - The feed lists work that was done. A skipped step
            // ("ITS extraction skipped (not requested)") gets no line, and
            // neither does Post-Processing (see _isQuietStep).
            if (step.state === 'skipped') return;
            if (this._isQuietStep(stepKey) && step.state !== 'failed') return;

            // Alan 12/31/26 - What came before this step.
            showMessagesUntil(step.started_at);
            if (step.state === 'running' || step.state === 'done' || step.state === 'failed') {
                const startItem = this.appendOverview({
                    message: `Starting ${label}...`,
                    icon: 'running',
                    ts: step.started_at,
                    key: `start:${stepKey}`,
                });
                // A step still marked running on a live job gets the elapsed ticker,
                // so a long alignment reads as working rather than stalled.
                if (step.state === 'running' && job.status === 'running') {
                    this._setLiveEntry(startItem, step.started_at ? step.started_at * 1000 : null);
                    // Alan 12/31/26 - Restore the progress line after a reload or reconnect.
                    this.renderStepProgress(job.progress?.[stepKey]?.message);
                }
            }
            // Alan 12/31/26 - What came during it.
            showMessagesUntil(step.ended_at);

            if (step.state === 'done') {
                this.appendOverview({
                    message: step.detail || `${label} complete`,
                    icon: 'done',
                    ts: step.ended_at,
                    duration: this._stepDuration(step),
                    key: `done:${stepKey}`,
                });
            } else if (step.state === 'failed') {
                this.appendOverview({
                    message: step.error ? `${label} failed: ${step.error}` : `${label} failed`,
                    icon: 'failed',
                    ts: step.ended_at,
                    key: `failed:${stepKey}`,
                });
            }
        });

        // Alan 12/31/26 - What came after the last step that is over.
        showMessagesUntil(Infinity);

        // Alan 7/10/26 - Restore MycoMap refresh fallback warnings when a user opens or reloads the status page.
        // Alan 12/31/26 - Moved below the messages, which have them too, with their time.
        const mycomapRefreshWarnings = Array.isArray(job.meta?.mycomap_refresh_warnings)
            ? job.meta.mycomap_refresh_warnings
            : [];
        mycomapRefreshWarnings.forEach(message => {
            this.appendOverview({ message, icon: 'failed', key: `msg:${message}` });
        });

        // Alan 7/18/26 - Explain the otherwise silent wait before a queued Mushroom Observer job starts.
        // Alan 8/31/26 - Count real entries, not DOM children: the placeholder row
        // now survives until the first entry arrives, and counting it here would
        // suppress this message on exactly the jobs that need it.
        if (job.status === 'queued' && this._feedItems.size === 0) {
            // Alan 7/18/26 - Identify the high-priority Mushroom Observer lane without claiming the current task can be preempted.
            const waitingMessage = job.meta?.source === 'mushroom_observer_single_tree'
                // Alan 12/23/26 - Shorter; "high-priority lane" meant nothing to a reader.
                ? 'Mushroom Observer tree queued; it starts when the worker finishes its current task.'
                : 'Job queued; waiting for a worker to start it.';
            // Alan 7/18/26 - Keep the queue state visible until normal worker overview events arrive.
            this.appendOverview({ message: waitingMessage, icon: 'running', key: 'job:queued' });
        }

        // 4. Handle terminal states
        if (job.status === 'completed') {
            // Alan 12/23/26 - Same key as the worker's live "Job complete" line.
            this.appendOverview({
                message: 'Job complete',
                icon: 'done',
                ts: this._parseTimestamp(job.ended_at),
                key: 'job:completed',
            });
            this.showSuccessState(job.result_files);

            // Check for transition from running -> completed via snapshot (missed event case)
            // OR if the job finished very recently (e.g. user refreshed page within 1 minute of completion)
            const oldStatus = this.lastStatus;
            const isTransition = oldStatus && oldStatus !== job.status;
            const endedAt = job.ended_at ? new Date(job.ended_at) : null;
            // Alan 12/17/26 - Run details (/job/<x>/status) is opened on purpose to read warnings and
            // logs, so a job that ended a moment ago must not send it back to the tree. A completion
            // watched live there still does.
            const isDetailsPage = document.getElementById('job-status-container')?.dataset.detailsPage === '1';
            const isRecent = (endedAt && !isDetailsPage) ? ((Date.now() - endedAt.getTime()) / 1000) < 60 : false;

            if ((isTransition || isRecent) && !this.isRedirecting) {
                const targetUrl = this.treeUrl;
                this.triggerRedirect(targetUrl);
            }
        } else if (job.status === 'failed') {
            this.showErrorPanel(job);
        }

        // Alan 8/5/26 - Close the stream once the job is terminal. Nothing further can
        // arrive, and leaving EventSource open held a server request slot (the pool is
        // only workers x threads) for as long as the tab stayed open. The server now
        // also closes terminal streams, so without this the browser would just keep
        // reconnecting every few seconds.
        if (job.status === 'completed' || job.status === 'failed') {
            this.disconnect();
            this.refreshDownloads();
        }

        this.lastStatus = job.status;

        // Hide skeleton loading
        document.querySelectorAll('.skeleton').forEach(el => {
            el.classList.remove('skeleton');
        });
    }

    handleEvent(event) {
        switch (event.type) {
            case 'job_state':
                this.handleJobState(event);
                break;
            case 'step_start':
                this.handleStepStart(event);
                break;
            case 'step_done':
                this.handleStepDone(event);
                break;
            case 'step_failed':
                this.handleStepFailed(event);
                break;
            case 'log':
                this.appendLog(event);
                break;
            case 'step_skipped':
                this.handleStepSkipped(event);
                break;
            case 'overview':
                // Alan 12/23/26 - A worker started before step_skipped existed
                // still announces skips as "skip:<step>" overview lines; treat
                // them as step_skipped and print nothing.
                if (String(event.key || '').startsWith('skip:')) {
                    this.handleStepSkipped({ step: event.key.slice(5) });
                    break;
                }
                // Server-sent messages carry their own key when they have a
                // meta-backed twin ("Job started"); otherwise dedupe on text.
                this.appendOverview({
                    ...event,
                    key: event.key || `msg:${event.message}`,
                });
                break;
            case 'heartbeat':
                this.handleHeartbeat(event);
                break;
            // Alan 12/31/26 - See app/services/tool_progress.py.
            case 'progress':
                this._noteActivity();
                this.renderStepProgress(event.message);
                break;
            case 'metric':
                // Optional: could update specific UI elements
                console.log('Metric:', event);
                break;
        }
    }

    handleJobState(event) {
        console.log('Job State Event:', event.status, event);
        this.updateStatusBadge(event.status);
        if (event.status !== 'queued') this.renderQueuePosition(null);

        // Update lastStatus tracking
        const oldStatus = this.lastStatus;
        this.lastStatus = event.status;

        if (event.status === 'completed') {
            console.log('Job Completed Event. Redirecting?', { isRedirecting: this.isRedirecting, url: event.view_url });
            this.showSuccessState(event.result_files);

            // Auto-redirect after delay
            if (!this.isRedirecting) {
                try {
                    const targetUrl = this.treeUrl || event.view_url;
                    this.triggerRedirect(targetUrl);
                } catch (err) {
                    console.error('Error calling triggerRedirect:', err);
                    window.reportClientError?.('job_status.redirect', err);
                }
            }

        } else if (event.status === 'failed') {
            this.showErrorPanel(event);
        }

        // Alan 8/5/26 - Same as the snapshot path: release the stream (and the server
        // request slot behind it) as soon as the job reaches a terminal state.
        if (event.status === 'completed' || event.status === 'failed') {
            this.disconnect();
            this.refreshDownloads();
        }
    }

    triggerRedirect(url) {
        if (this.isRedirecting) return;
        this.isRedirecting = true;

        this.appendOverview({
            message: 'Redirecting to tree viewer...',
            icon: 'running',
            key: 'job:redirecting',
        });

        setTimeout(() => {
            window.location.replace(url);
        }, 500);
    }

    handleStepStart(event) {
        // A step that starts is part of this job, so its light is shown
        const stepEl = this.stepElements[event.step];
        if (stepEl) stepEl.style.display = '';

        // Update timeline
        this.updateStepState(event.step, 'running');

        // Update current step card
        this.updateCurrentStep(event.label, event.detail || '', 'running');

        // Add to overview
        this._stepLabels[event.step] = event.label || event.step;
        const startedAt = event.ts ? event.ts * 1000 : Date.now();
        this._stepStarts[event.step] = startedAt;
        this._noteActivity();
        // Alan 12/23/26 - Its light still runs; the feed skips its line.
        if (this._isQuietStep(event.step)) return;
        const item = this.appendOverview({
            message: `Starting ${event.label}...`,
            icon: 'running',
            ts: event.ts,
            key: `start:${event.step}`,
        });
        this._setLiveEntry(item, startedAt);
    }

    handleStepDone(event) {
        // Update timeline
        this.updateStepState(event.step, 'done');

        // A finished step is what makes new artifacts downloadable, so refresh
        // on the event rather than waiting out the fallback poll.
        this.refreshDownloads();

        // Add to overview
        this._noteActivity();
        this._freezeLiveEntry();
        // Alan 12/31/26 - The tool has exited, so its last progress line no longer holds.
        this.renderStepProgress('');
        // Alan 12/23/26 - See _isQuietStep.
        if (this._isQuietStep(event.step)) return;
        const started = this._stepStarts[event.step];
        this.appendOverview({
            message: event.detail || `${this._stepLabels[event.step] || event.step} complete`,
            icon: 'done',
            ts: event.ts,
            duration: started ? ((event.ts ? event.ts * 1000 : Date.now()) - started) / 1000 : null,
            key: `done:${event.step}`,
        });
    }

    // Alan 12/23/26 - Post-Processing does no work of its own in a normal run
    // (every file is written by the steps before it), so its "Starting
    // Post-Processing..." / "All files ready" pair, a second apart, only stood
    // between the tree and "Job complete". It keeps its light and its failure line.
    _isQuietStep(stepKey) {
        return stepKey === 'post';
    }

    // Alan 12/23/26 - A step this job will not run: hide its light and print
    // nothing. The feed used to say "ITS extraction skipped (not requested)".
    handleStepSkipped(event) {
        const stepEl = this.stepElements[event.step];
        if (!stepEl) return;
        this.updateStepState(event.step, 'skipped');
        stepEl.style.display = 'none';
    }

    handleStepFailed(event) {
        // Update timeline
        this.updateStepState(event.step, 'failed');

        // Alan 8/31/26 - The feed used to go silent on a failure: only the card and
        // the error panel changed, and the ✗ line appeared solely after a reload.
        this._noteActivity();
        this._freezeLiveEntry();
        const label = this._stepLabels[event.step] || event.step;
        this.appendOverview({
            message: event.error ? `${label} failed: ${event.error}` : `${label} failed`,
            icon: 'failed',
            ts: event.ts,
            key: `failed:${event.step}`,
        });

        // Update current step card
        this.updateCurrentStepFailed(event);
    }

    // Alan 8/31/26 - Long steps publish these every 30s (see step_heartbeat in
    // app/workers/events.py). They carry no new information beyond "the worker is
    // alive", which is exactly what a two-hour RAxML run needs the page to say.
    handleHeartbeat(event) {
        this._noteActivity();
        if (event.step && event.elapsed_seconds != null && !this._stepStarts[event.step]) {
            this._stepStarts[event.step] = Date.now() - event.elapsed_seconds * 1000;
        }
        this._updateLiveEntry();
    }

    updateStatusBadge(status) {
        const badge = this.elements.statusBadge;
        badge.className = `status-badge ${status}`;

        const statusText = {
            queued: 'Queued',
            running: 'Running',
            completed: 'Completed',
            failed: 'Failed',
        };

        badge.textContent = statusText[status] || status;
    }

    updateTimeline(steps) {
        for (const [stepKey, stepInfo] of Object.entries(steps)) {
            const stepEl = this.stepElements[stepKey];
            if (!stepEl) continue;

            // Alan 12/23/26 - Only steps that are part of this job get a light.
            // "undecided" marks a step the worker does not expect to run; it
            // appears if the step starts after all (see handleStepStart).
            const notInJob = !stepInfo.state || stepInfo.state === 'skipped'
                || (stepInfo.state === 'queued' && stepInfo.undecided);
            stepEl.style.display = notInJob ? 'none' : '';

            this.updateStepState(stepKey, stepInfo.state, stepInfo.label);
        }
    }

    updateStepState(stepKey, state, label) {
        const stepEl = this.stepElements[stepKey];
        if (!stepEl) return;

        const indicator = stepEl.querySelector('.step-indicator');
        const labelEl = stepEl.querySelector('.step-label');

        // Update indicator
        indicator.className = `step-indicator ${state}`;
        indicator.textContent = this.stepIcons[state] || '○';

        // Update label
        if (labelEl) {
            labelEl.className = `step-label ${state}`;
            if (label) {
                labelEl.textContent = label;
            }
        }
    }

    // Swap only the card's state class. Assigning className here used to wipe the
    // template's padding, background, rounding and shadow, leaving the text against
    // the left border and the status dot overlapping it.
    setCurrentStepState(status) {
        const card = this.elements.currentStepCard;
        card.classList.remove('running', 'queued', 'pending', 'completed', 'failed', 'cancelled');
        if (status) card.classList.add(status);
        return card;
    }

    // Alan 12/31/26 - An empty message hides the line.
    renderStepProgress(message) {
        const el = this.elements.currentStepProgress;
        if (!el) return;
        el.textContent = message || '';
        el.classList.toggle('hidden', !message);
    }

    updateCurrentStep(name, detail, status) {
        // Alan 12/31/26 - A new step starts without the old one's progress line.
        this.renderStepProgress('');
        const card = this.setCurrentStepState(status);
        card.style.display = 'block';

        this.elements.currentStepName.textContent = name;
        this.elements.currentStepDetail.textContent = detail;
    }

    updateCurrentStepFailed(event) {
        this.setCurrentStepState('failed');
        // Alan 12/31/26 - The error takes the place of the progress line.
        this.renderStepProgress('');

        // Alan 12/23/26 - The step's label, not its key ("tree Failed").
        this.elements.currentStepName.textContent =
            `${this._stepLabels[event.step] || event.step} failed`;
        this.elements.currentStepDetail.textContent = event.error;
    }

    // Alan 8/23/26 - Build one terminal row from text only. Everything here arrives
    // over SSE, so nothing is interpolated into markup: the tag and the line become
    // text nodes and the stream only ever contributes a known class name.
    _buildLogLine(tagText, lineText, stream) {
        const lineEl = document.createElement('div');
        lineEl.className = 'log-line';
        if (JobStatusClient.LOG_STREAM_CLASSES.has(stream)) {
            lineEl.classList.add(stream);
        }

        const tagEl = document.createElement('span');
        tagEl.className = 'log-tag';
        tagEl.textContent = tagText;
        lineEl.appendChild(tagEl);
        lineEl.appendChild(document.createTextNode(lineText == null ? '' : String(lineText)));
        return lineEl;
    }

    // Alan 8/23/26 - A long alignment or tree run emits thousands of lines; without a
    // cap the node count grows for the whole lifetime of the tab.
    _trimTerminal(container) {
        while (container.childElementCount > JobStatusClient.MAX_LOG_LINES) {
            container.removeChild(container.firstElementChild);
        }
    }

    appendLog(event) {
        const container = this.elements.terminalContent;

        // Alan 8/23/26 - event.step is absent on some worker log events; String() keeps
        // this from throwing the way `event.step.toUpperCase()` did.
        const step = String(event.step || 'log').toUpperCase();
        this._noteActivity();
        container.appendChild(this._buildLogLine(`[${step}]`, event.line, event.stream));
        this._trimTerminal(container);

        // Autoscroll
        if (this.autoscroll) {
            container.scrollTop = container.scrollHeight;
        }
    }

    // ------------------------------------------------------------------
    // Activity Feed
    // ------------------------------------------------------------------

    _parseTimestamp(value) {
        if (value == null) return null;
        if (typeof value === 'number') return value;          // worker events: unix seconds
        const parsed = Date.parse(String(value));
        return Number.isNaN(parsed) ? null : parsed / 1000;
    }

    _formatClock(tsSeconds) {
        const ts = this._parseTimestamp(tsSeconds);
        if (ts == null) return '';
        return new Date(ts * 1000).toLocaleTimeString([], {
            hour: '2-digit', minute: '2-digit', second: '2-digit',
        });
    }

    _formatDuration(seconds) {
        const total = Math.max(0, Math.round(Number(seconds) || 0));
        if (total < 60) return `${total}s`;
        const mins = Math.floor(total / 60);
        const secs = total % 60;
        if (mins < 60) return `${mins}m ${String(secs).padStart(2, '0')}s`;
        return `${Math.floor(mins / 60)}h ${String(mins % 60).padStart(2, '0')}m`;
    }

    _stepDuration(step) {
        if (!step || !step.started_at || !step.ended_at) return null;
        return step.ended_at - step.started_at;
    }

    // The template ships one placeholder row; drop it the first time real
    // content arrives rather than clearing the whole feed on every snapshot.
    _clearFeedPlaceholder() {
        const placeholder = this.elements.overviewFeed.querySelector('.overview-placeholder');
        if (placeholder) placeholder.remove();
    }

    // Alan 9/22/26 - Show where a queued job stands. `info` comes from
    // get_queue_position() in app/workers/queue.py; null hides the line.
    renderQueuePosition(info) {
        const el = this.elements.queuePosition;
        if (!el) return;
        this._queueInfo = info || null;
        const text = this._queuePositionText(this._queueInfo);
        // Only touch the DOM on a real change: the element is aria-live.
        if (el.textContent !== text) el.textContent = text;
        el.classList.toggle('hidden', !text);

        // Alan 12/6/26 - "running for N min" ages while the stream is silent
        // (it only re-sends on change), so re-render once a minute while waiting.
        const waiting = !!(info && info.state === 'waiting');
        if (waiting && !this._queueTicker) {
            this._queueTicker = setInterval(() => this.renderQueuePosition(this._queueInfo), 30000);
        } else if (!waiting && this._queueTicker) {
            clearInterval(this._queueTicker);
            this._queueTicker = null;
        }
    }

    // Alan 12/6/26 - Say what is running ahead and why the long-run queue is
    // serial; the old "single trees are not held up" line was wrong for
    // RAxML/MrBayes, which always go to that queue.
    _queuePositionText(info) {
        if (info && info.state === 'scheduled') {
            return 'Waiting for an outside service (such as MycoMap BLAST) to finish. '
                + 'This job rejoins the queue automatically when it is ready, at the back of the line.';
        }
        if (!(info && info.state === 'waiting' && Number.isFinite(info.position))) return '';

        const bulk = info.lane === 'bulk';
        const lane = bulk || info.lane === 'network' ? 'long-run queue' : 'queue';
        const ahead = info.position - 1;
        let text = ahead === 0
            ? `Queued: next in line in the ${lane}.`
            : `Queued: position ${info.position.toLocaleString()} of `
                + `${Number(info.queue_length || info.position).toLocaleString()} in the ${lane}, `
                + `${ahead.toLocaleString()} job${ahead === 1 ? '' : 's'} waiting ahead of this one.`;

        const running = Number(info.running);
        if (running > 0) {
            text += ` ${running === 1 ? '1 job is' : `${running.toLocaleString()} jobs are`} running on it now`;
            const since = info.running_since ? Date.parse(info.running_since) : NaN;
            if (Number.isFinite(since)) {
                const minutes = Math.max(0, Math.floor((Date.now() - since) / 60000));
                const span = minutes < 60 ? `${minutes} min`
                    : `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
                text += minutes < 1 ? ' (started under a minute ago)' : ` (started ${span} ago)`;
            }
            text += '.';
        }
        if (bulk) {
            text += ' RAxML-NG and MrBayes trees and batch imports share this queue and run one at a time,'
                + ' so this job starts when the ones ahead finish. It keeps its place if you close this page.';
        }
        return text;
    }

    _noteActivity() {
        this._lastActivityAt = Date.now();
    }

    appendOverview(event) {
        const feed = this.elements.overviewFeed;
        const key = event.key || null;

        // A reconnect re-sends the snapshot; anything already on screen stays put.
        if (key && this._feedItems.has(key)) {
            return this._feedItems.get(key);
        }
        this._clearFeedPlaceholder();

        const item = document.createElement('div');
        item.className = 'overview-item flex gap-3 text-gray-600 dark:text-gray-300';

        const iconMap = {
            done: '✓',
            running: '⋯',
            skipped: '○',
            failed: '✗',
        };
        // Alan 8/23/26 - Only the four known keys may reach the class attribute.
        const iconClass = Object.prototype.hasOwnProperty.call(iconMap, event.icon) ? event.icon : 'running';

        const iconEl = document.createElement('span');
        iconEl.className = `overview-icon ${iconClass}`;
        iconEl.textContent = iconMap[iconClass];

        const msgEl = document.createElement('span');
        msgEl.className = 'overview-message';
        let message = event.message == null ? '' : String(event.message);
        if (event.duration != null) {
            message += ` (${this._formatDuration(event.duration)})`;
        }
        msgEl.textContent = message;

        // Filled in by the ticker while this entry is the one in progress.
        const liveEl = document.createElement('span');
        liveEl.className = 'overview-live';
        msgEl.appendChild(liveEl);

        const timeEl = document.createElement('span');
        timeEl.className = 'overview-time';
        timeEl.textContent = this._formatClock(event.ts != null ? event.ts : Date.now() / 1000);

        item.appendChild(iconEl);
        item.appendChild(msgEl);
        item.appendChild(timeEl);
        item._liveEl = liveEl;
        feed.appendChild(item);
        if (key) this._feedItems.set(key, item);

        // Scroll to bottom
        feed.scrollTop = feed.scrollHeight;
        return item;
    }

    // Alan 8/31/26 - "Starting Tree Building..." on its own is indistinguishable
    // from a hung worker after the first few minutes. The entry for the step in
    // progress carries a running clock, plus how long ago the worker last said
    // anything (tool output or a heartbeat), so a slow step and a dead one look
    // different on screen.
    _setLiveEntry(item, startedAtMs) {
        if (!item) return;
        this._liveEntry = item;
        item._liveStart = startedAtMs || Date.now();
        this._updateLiveEntry();
        if (!this._feedTicker) {
            this._feedTicker = setInterval(() => this._updateLiveEntry(), 1000);
        }
    }

    _freezeLiveEntry() {
        if (this._liveEntry && this._liveEntry._liveEl) {
            this._liveEntry._liveEl.textContent = '';
        }
        this._liveEntry = null;
        if (this._feedTicker) {
            clearInterval(this._feedTicker);
            this._feedTicker = null;
        }
    }

    _updateLiveEntry() {
        const item = this._liveEntry;
        if (!item || !item._liveEl || !item.isConnected) return;

        const elapsed = (Date.now() - item._liveStart) / 1000;
        let text = ` — running ${this._formatDuration(elapsed)}`;
        if (this._lastActivityAt) {
            const quietFor = (Date.now() - this._lastActivityAt) / 1000;
            // Heartbeats arrive every 30s, so three missed ones is a real silence
            // worth showing rather than a gap between them.
            text += quietFor < 95
                ? ', worker active'
                : `, no output for ${this._formatDuration(quietFor)}`;
        }
        item._liveEl.textContent = text;
    }

    populateLogTails(logTails) {
        const container = this.elements.terminalContent;

        // Alan 8/23/26 - A reconnect (bfcache restore, dropped stream) re-delivers the
        // snapshot; without this the same tail would be appended to the terminal again.
        if (this._logTailsPopulated) return;
        this._logTailsPopulated = true;

        // Combine and sort by time (we don't have timestamps, just show in order)
        for (const [logName, lines] of Object.entries(logTails || {})) {
            for (const line of lines) {
                if (!line.trim()) continue;
                container.appendChild(
                    this._buildLogLine(`[${String(logName).toUpperCase()}]`, line, null)
                );
            }
        }
        this._trimTerminal(container);

        // Scroll to bottom
        if (this.autoscroll) {
            container.scrollTop = container.scrollHeight;
        }
    }

    showSuccessState(resultFiles) {
        // Stop elapsed timer
        if (this.elapsedTimer) {
            clearInterval(this.elapsedTimer);
            // Alan 8/23/26 - startElapsedTimer() returns early while this is truthy, so a
            // stale id here would make the timer unrestartable.
            this.elapsedTimer = null;
        }

        // Update current step card
        const card = this.setCurrentStepState('completed');
        this.elements.currentStepName.textContent = 'Pipeline Complete';
        this.elements.currentStepDetail.textContent = 'Ready to view results';
        // Alan 12/31/26 - Nothing is running any more.
        this.renderStepProgress('');
        // Alan 11/18/26 - A visitor returning to a finished job is not redirected, and the
        // View button sits at the foot of the page, far below the fold on a phone (one
        // visitor reopened this page twice and never reached the tree). Offer it in this
        // card too, and open the card even when the job's step details have expired.
        card.style.display = 'block';
        if (this.elements.viewTreeTopBtn) this.elements.viewTreeTopBtn.style.display = '';

        // Enable View Tree button
        const btn = this.elements.viewTreeBtn;
        if (btn && resultFiles) {
            btn.classList.remove('disabled');
            btn.setAttribute('aria-disabled', 'false');
            btn.href = this.treeUrl;
        }

        // Alan 12/23/26 - Was a second, keyless "Pipeline complete! View your tree
        // below." under the worker's "Job complete", stamped with the page-load
        // time. Same key now, so it only fills in when nothing else said it.
        this.appendOverview({
            message: 'Job complete',
            icon: 'done',
            key: 'job:completed',
        });
    }

    showErrorPanel(errorInfo) {
        // Stop elapsed timer
        if (this.elapsedTimer) {
            clearInterval(this.elapsedTimer);
            this.elapsedTimer = null;
        }

        const panel = this.elements.errorPanel;
        panel.style.display = 'block';

        // Fill in error details
        const stepLabel = errorInfo.failed_step_label || errorInfo.failed_step || 'Unknown Step';
        const tool = errorInfo.tool || '';
        const exitCode = errorInfo.exit_code;
        const errorSummary = errorInfo.error_summary || 'An error occurred';
        const stderrTail = errorInfo.stderr_tail || [];

        // Alan 8/5/26 - A job killed mid-run (server restart, OOM) never reaches the
        // failure handler, so it has no step or error of its own. Report the
        // interruption plainly instead of "Unknown Step Failed / An error occurred".
        const wasInterrupted = !!errorInfo.interrupted;
        const wasRequeued = !!errorInfo.requeued_after_interrupt;

        // Title
        panel.querySelector('.error-title').textContent = wasInterrupted
            ? (wasRequeued ? 'Interrupted - Restarted Automatically' : 'Job Interrupted')
            : `${stepLabel} Failed`;

        // What happened
        let whatHappened = errorSummary;
        if (wasInterrupted) {
            whatHappened = stepLabel && stepLabel !== 'Unknown Step'
                ? `The server restarted while this job was in "${stepLabel}".`
                : 'The server restarted while this job was running.';
        } else if (tool && exitCode !== undefined && exitCode !== null) {
            whatHappened = `${tool.toUpperCase()} exited with code ${exitCode}`;
        } else if (tool) {
            whatHappened = `${tool.toUpperCase()} failed during ${stepLabel}`;
        }
        panel.querySelector('.error-what').textContent = whatHappened;

        // Alan 8/5/26 - Widened the "why" heuristics. Previously only one case was
        // recognised and everything else echoed the raw exception, which for tool
        // failures is often unreadable.
        let why = errorSummary;
        const haystack = `${errorSummary} ${stderrTail.join(' ')}`.toLowerCase();
        if (wasInterrupted) {
            why = wasRequeued
                ? 'Nothing is wrong with your data. The job was resubmitted automatically and will run again from the start - you can leave this page open.'
                : 'Nothing is wrong with your data - the server restarted mid-run. Please submit the job again.';
        } else if (errorSummary.includes('at least 2 sequences')) {
            why = 'You need at least 2 sequences to build a tree. If you have a single sequence, enable BLAST to find related sequences.';
        } else if (haystack.includes('cpu-time allowance') || haystack.includes('sigxcpu') || haystack.includes('cpu limit')) {
            why = 'This analysis needed more processing time than the server allowance. Dikarya stopped only this job so the website and other queued work could remain available. Try MAFFT or FastTree; if it happens again, contact Alan below.';
        } else if (haystack.includes('out of memory') || haystack.includes('bad_alloc') || haystack.includes('cannot allocate') || haystack.includes('memory pressure')) {
            why = 'The analysis exceeded the memory available to one job, so it was stopped before it could take down the site. Try removing some sequences; if the dataset should fit, contact Alan below.';
        } else if (haystack.includes('timeout') || haystack.includes('timed out')) {
            why = 'The job exceeded its time limit and was stopped without crashing the site. Try fewer sequences or a faster method such as MAFFT or FastTree; if it happens again, contact Alan below.';
        } else if (haystack.includes('invalid dna') || haystack.includes('invalid symbol') || haystack.includes('contains invalid')) {
            why = 'One or more sequences contain characters that are not valid DNA. Check for pasted labels or punctuation on sequence lines.';
        } else if (haystack.includes('binary not found') || haystack.includes('no such file or directory')) {
            why = 'A required tool could not be run on the server. This is a server-side problem, not a problem with your data - please report it.';
        } else if (haystack.includes('empty') && haystack.includes('alignment')) {
            why = 'The alignment came out empty. This usually means the sequences had no overlapping region, or trimming removed everything.';
        // Alan 8/5/26 - MycoMap queue failures had no "why" of their own, so the
        // whole backlog paragraph was echoed into both columns.
        } else if (haystack.includes('mycomap')) {
            why = 'Nothing is wrong with your data or your observation. MycoMap runs the BLAST search that supplies this tree\'s sequences, and its queue is shared with every other MycoMap user - when it is busy, results can take much longer than usual to appear.';
        }

        // Alan 8/5/26 - Both fields default to the raw error summary, so any failure
        // that matched no heuristic printed the identical text under "What happened"
        // and again under "Why". Show the explanation once and give it the full width.
        const whyEl = panel.querySelector('.error-why');
        const whyColumn = whyEl.parentElement;
        const whatColumn = panel.querySelector('.error-what').parentElement;
        if (why === whatHappened) {
            if (whyColumn) whyColumn.style.display = 'none';
            if (whatColumn) whatColumn.classList.add('md:col-span-2');
        } else {
            whyEl.textContent = why;
            if (whyColumn) whyColumn.style.display = '';
            if (whatColumn) whatColumn.classList.remove('md:col-span-2');
        }

        // Relevant output. stderr is the most useful thing we have; fall back to
        // the traceback tail so the panel is never blank.
        const output = stderrTail.length > 0
            ? stderrTail
            : (errorInfo.traceback_tail || []);
        const stderrEl = panel.querySelector('.error-stderr');
        // Alan 8/5/26 - Hide the output section when the only thing we could put in
        // it is the error summary that is already displayed above.
        if (output.length > 0) {
            stderrEl.textContent = output.join('\n');
            if (stderrEl.parentElement) stderrEl.parentElement.style.display = '';
        } else {
            stderrEl.textContent = '';
            if (stderrEl.parentElement) stderrEl.parentElement.style.display = 'none';
        }

        // Hide current step card
        this.elements.currentStepCard.style.display = 'none';
    }

    startElapsedTimer() {
        if (this.elapsedTimer) return;

        this.updateElapsedTime();
        this.elapsedTimer = setInterval(this.updateElapsedTime, 1000);
    }

    updateElapsedTime() {
        if (!this.startTime) return;

        const now = new Date();
        const elapsed = (now - this.startTime) / 1000;
        this.elements.elapsedTime.textContent = this.formatDuration(elapsed);
    }

    formatDuration(seconds) {
        const mins = Math.floor(seconds / 60);
        const secs = Math.floor(seconds % 60);

        if (mins > 0) {
            return `${mins}m ${secs}s`;
        }
        return `${secs}s`;
    }

    toggleAutoscroll() {
        this.autoscroll = !this.autoscroll;
        document.getElementById('autoscroll-checkbox').checked = this.autoscroll;
    }

    clearTerminal() {
        this.elements.terminalContent.replaceChildren();
        // Alan 8/23/26 - A manual clear should not stop a later snapshot restoring the tail.
        this._logTailsPopulated = false;
    }
}

// Initialize on page load
document.addEventListener('DOMContentLoaded', () => {
    // Get job ID from data attribute or URL
    const container = document.getElementById('job-status-container');
    const jobId = container?.dataset.jobId || window.location.pathname.split('/').filter(Boolean).pop();

    if (!jobId) {
        console.error('No job ID found');
        return;
    }

    // Create client and connect
    window.jobStatusClient = new JobStatusClient(jobId);
    window.jobStatusClient.connect();

    // Setup terminal controls
    const autoscrollCheckbox = document.getElementById('autoscroll-checkbox');
    if (autoscrollCheckbox) {
        autoscrollCheckbox.addEventListener('change', (e) => {
            window.jobStatusClient.autoscroll = e.target.checked;
        });
    }

    const clearBtn = document.getElementById('clear-terminal-btn');
    if (clearBtn) {
        clearBtn.addEventListener('click', () => {
            window.jobStatusClient.clearTerminal();
        });
    }

    // Setup tab switching
    const tabBtns = document.querySelectorAll('.tab-btn');
    console.log('Found tab buttons:', tabBtns.length);
    tabBtns.forEach(btn => {
        btn.addEventListener('click', () => {
            const tabName = btn.dataset.tab;
            console.log('Tab clicked:', tabName);

            // Update button active states
            tabBtns.forEach(b => b.classList.remove('active'));
            btn.classList.add('active');

            // Update content visibility
            document.querySelectorAll('.tab-content').forEach(pane => {
                pane.classList.remove('active');
                pane.style.display = 'none';
            });

            const targetPane = document.getElementById(`pane-${tabName}`);
            console.log('Target pane:', targetPane);
            if (targetPane) {
                targetPane.classList.add('active');
                targetPane.style.display = 'block';
            }

            // Load content on first switch to each tab
            if (tabName === 'sequences' && !window.sequencesLoaded) {
                loadSequences();
            }
            if (tabName === 'aligned' && !window.alignedLoaded) {
                loadAligned();
            }
            if (tabName === 'pipeline-log' && !window.pipelineLogLoaded) {
                loadLog('pipeline', 'pipeline-log-content');
            }
            if (tabName === 'alignment-log' && !window.alignmentLogLoaded) {
                loadLog('alignment', 'alignment-log-content');
            }
            if (tabName === 'tree-log' && !window.treeLogLoaded) {
                loadLog('tree_builder', 'tree-log-content');
            }
        });
    });

    // Generic function to load log files
    // Alan 8/23/26 - A tab can be clicked repeatedly before the first response lands.
    // Without an in-flight marker each click started another full download.
    const inFlightLoads = new Set();

    async function loadLog(logName, elementId) {
        if (inFlightLoads.has(logName)) return;
        inFlightLoads.add(logName);
        const content = document.getElementById(elementId);
        content.textContent = 'Loading log...';

        try {
            const response = await fetch(`/api/job/${jobId}/logs/${logName}`);

            if (!response.ok) {
                content.textContent = `Log not available yet. (Status: ${response.status})`;
                return;
            }

            const logText = await response.text();
            content.textContent = logText || '(Empty log)';

            // Alan 12/31/26 - While the job runs its logs still grow, so opening the tab
            // again fetches them again. The live terminal no longer repeats them.
            if (!['completed', 'failed'].includes(window.jobStatusClient?.lastStatus)) return;

            // Mark as loaded
            if (logName === 'pipeline') window.pipelineLogLoaded = true;
            if (logName === 'alignment') window.alignmentLogLoaded = true;
            if (logName === 'tree_builder') window.treeLogLoaded = true;

        } catch (err) {
            console.error(`Failed to load ${logName} log:`, err);
            // logName is one of three fixed identifiers, never user text.
            window.reportClientError?.(`job_status.load_log.${logName}`, err);
            content.textContent = 'Failed to load log.';
        } finally {
            // Cleared either way so a failed load stays retryable.
            inFlightLoads.delete(logName);
        }
    }

    // Function to load input sequences
    async function loadSequences() {
        if (inFlightLoads.has('sequences')) return;
        inFlightLoads.add('sequences');
        const content = document.getElementById('sequence-content');
        const title = document.getElementById('sequence-title');
        const count = document.getElementById('sequence-count');

        try {
            // Alan 12/17/26 - /download/fasta/original was renamed /processed: it is the processed input, not the submission.
            const response = await fetch(`/api/job/${jobId}/download/fasta/processed`);

            if (!response.ok) {
                content.textContent = 'Sequences not available yet.';
                return;
            }

            const fastaText = await response.text();
            content.textContent = fastaText;

            // Count sequences (lines starting with >)
            const seqCount = (fastaText.match(/^>/gm) || []).length;
            count.textContent = `${seqCount} sequence${seqCount !== 1 ? 's' : ''}`;

            title.textContent = 'Input Sequences';

            window.sequencesLoaded = true;
        } catch (err) {
            console.error('Failed to load sequences:', err);
            window.reportClientError?.('job_status.load_sequences', err);
            content.textContent = 'Failed to load sequences.';
        } finally {
            inFlightLoads.delete('sequences');
        }
    }

    // Function to load aligned sequences
    async function loadAligned() {
        if (inFlightLoads.has('aligned')) return;
        inFlightLoads.add('aligned');
        const content = document.getElementById('aligned-content');
        const title = document.getElementById('aligned-title');
        const count = document.getElementById('aligned-count');

        console.log('Loading aligned sequences for job:', jobId);
        content.textContent = 'Loading aligned sequences...';

        try {
            const response = await fetch(`/api/job/${jobId}/download/fasta/aligned`);
            console.log('Aligned response status:', response.status);

            if (!response.ok) {
                const errorText = await response.text();
                console.error('Aligned fetch failed:', response.status, errorText);
                content.textContent = `Aligned sequences not available yet.\n(Status: ${response.status})`;
                return;
            }

            const fastaText = await response.text();

            // Check if it looks like FASTA (starts with >)
            if (!fastaText.startsWith('>')) {
                console.error('Response does not look like FASTA:', fastaText.substring(0, 100));
                content.textContent = 'Aligned sequences not available yet.';
                return;
            }

            content.textContent = fastaText;

            // Count sequences (lines starting with >)
            const seqCount = (fastaText.match(/^>/gm) || []).length;
            count.textContent = `${seqCount} sequence${seqCount !== 1 ? 's' : ''}`;

            title.textContent = 'Aligned Sequences';

            window.alignedLoaded = true;
            console.log('Aligned sequences loaded successfully');
        } catch (err) {
            console.error('Failed to load aligned sequences:', err);
            window.reportClientError?.('job_status.load_alignment', err);
            content.textContent = 'Failed to load aligned sequences.';
        } finally {
            inFlightLoads.delete('aligned');
        }
    }
});

// Alan 8/23/26 - Cleanup when the page is hidden. `pagehide` rather than
// `beforeunload`, which disqualifies the page from the back/forward cache in
// Firefox; the paired `pageshow` below reconnects a restored page so it cannot sit
// on stale status with a dead stream.
window.addEventListener('pagehide', () => {
    if (window.jobStatusClient) {
        window.jobStatusClient.disconnect();
    }
});

window.addEventListener('pageshow', (event) => {
    if (!event.persisted) return;
    const client = window.jobStatusClient;
    // A terminal job has nothing more to stream, and the snapshot it already
    // rendered is still correct.
    if (!client || client.eventSource) return;
    if (client.lastStatus === 'completed' || client.lastStatus === 'failed') return;
    client.connect();
});
