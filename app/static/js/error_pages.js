// Alan 12/8/26 - New: shared script for the Dikarya error pages (replaces the bare framework/nginx pages).
// Dikarya error pages (templates/errors/error.html, static/errors/unavailable.html).
// Two jobs, both optional per page:
//   * "Copy" next to the error ID.
//   * <body data-wait-for-health="1">: Dikarya is restarting or its database is.
//     Ask /health every few seconds and reload the page as soon as it answers
//     200, so the visitor lands where they were going without pressing anything.
//     /health answers 503 while the database is down and nginx answers 502
//     while Gunicorn is, so one check covers both. Gives up after ~5 minutes and
//     says so, rather than polling a broken site forever.
(function () {
    'use strict';

    document.querySelectorAll('[data-copy]').forEach(function (button) {
        var idleLabel = button.textContent;
        var resetTimer = null;
        button.addEventListener('click', function () {
            var text = button.getAttribute('data-copy') || '';
            var done = function () {
                button.textContent = 'Copied';
                clearTimeout(resetTimer);
                resetTimer = setTimeout(function () { button.textContent = idleLabel; }, 1500);
            };
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(text).then(done, function () {});
            }
        });
    });

    // Reload as a GET of the same address. location.reload() would repeat the
    // request that failed, and when that was a form POST the browser resubmits
    // it, which can create the same thing twice. A URL with a fragment needs
    // reload(): replace() to the same URL is only a scroll to the fragment.
    function reloadSafely() {
        if (window.location.hash) window.location.reload();
        else window.location.replace(window.location.href);
    }

    document.querySelectorAll('[data-reload]').forEach(function (button) {
        button.addEventListener('click', reloadSafely);
    });

    var body = document.body;
    if (!body || body.getAttribute('data-wait-for-health') !== '1') return;

    var status = document.getElementById('ep-status');
    var POLL_SECONDS = 5;
    var GIVE_UP_AFTER_MS = 5 * 60 * 1000;
    var firstWait = Math.max(3, Math.min(60, Number(body.getAttribute('data-retry-after')) || POLL_SECONDS));
    var started = Date.now();
    var countdownTimer = null;

    function say(html) {
        if (status) status.innerHTML = html;
    }

    function waitThenCheck(seconds) {
        var left = seconds;
        clearInterval(countdownTimer);
        say('<span class="ep-dot" aria-hidden="true"></span>Checking again in ' + left + ' s…');
        countdownTimer = setInterval(function () {
            left -= 1;
            if (left <= 0) {
                clearInterval(countdownTimer);
                check();
                return;
            }
            say('<span class="ep-dot" aria-hidden="true"></span>Checking again in ' + left + ' s…');
        }, 1000);
    }

    function check() {
        say('<span class="ep-dot" aria-hidden="true"></span>Checking whether Dikarya is back…');
        var controller = window.AbortController ? new AbortController() : null;
        var timeout = setTimeout(function () { if (controller) controller.abort(); }, 8000);
        fetch('/health', { cache: 'no-store', signal: controller ? controller.signal : undefined })
            .then(function (response) {
                clearTimeout(timeout);
                if (response.ok) {
                    say('<span class="ep-dot" aria-hidden="true"></span>Back up. Reloading…');
                    reloadSafely();
                    return;
                }
                retryOrStop();
            })
            .catch(function () {
                clearTimeout(timeout);
                retryOrStop();
            });
    }

    function retryOrStop() {
        if (Date.now() - started > GIVE_UP_AFTER_MS) {
            say('This is taking longer than usual. Try reloading in a few minutes.');
            return;
        }
        waitThenCheck(POLL_SECONDS);
    }

    waitThenCheck(firstWait);
})();
