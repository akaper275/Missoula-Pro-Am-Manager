/*
 * csp_handlers.js — Global event delegation for data-attribute-driven UI hooks.
 *
 * Replaces inline event handlers (onclick="...", onerror="...", etc.)
 * so the app can run under a strict Content-Security-Policy that drops 'unsafe-inline'
 * from script-src. Inline event handlers cannot be nonced and are blocked by such a CSP.
 *
 * Wired to: [data-print], [data-close-window], [data-reload], [data-history-back],
 *           [data-confirm] (fallback when #confirmModal is absent), [data-hide-on-error].
 * Per-template handlers (data-toggle-partner, data-action="copy-share-link", etc.)
 * live in their own templates' <script> blocks.
 *
 * SECURITY FIX (CSO #7): part of the migration to nonce-based CSP.
 */
(function () {
    'use strict';

    function hasConfirmModal() {
        return Boolean(document.getElementById('confirmModal'));
    }

    function applyHideOnError(img) {
        if (!img || !img.hasAttribute('data-hide-on-error')) return;
        var mode = img.getAttribute('data-hide-on-error');
        if (mode === 'opacity') {
            img.style.opacity = '0';
        } else if (mode === 'display') {
            img.style.display = 'none';
        } else if (mode === 'parent-opacity' && img.parentElement) {
            img.parentElement.style.opacity = '0';
        }
    }

    function sweepBrokenImages() {
        document.querySelectorAll('img[data-hide-on-error]').forEach(function (img) {
            if (img.complete && img.naturalWidth === 0) {
                applyHideOnError(img);
            }
        });
    }

    // Image load errors do not bubble — must listen in capture phase.
    document.addEventListener('error', function (event) {
        var target = event.target;
        if (!target || target.tagName !== 'IMG' || !target.hasAttribute('data-hide-on-error')) {
            return;
        }
        applyHideOnError(target);
    }, true);

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', sweepBrokenImages);
    } else {
        sweepBrokenImages();
    }

    // ----- Click delegation -------------------------------------------------
    document.addEventListener('click', function (event) {
        var target = event.target;
        if (!target || typeof target.closest !== 'function') return;

        // [data-print] — invoke browser print
        var printer = target.closest('[data-print]');
        if (printer) {
            event.preventDefault();
            window.print();
            return;
        }

        // [data-close-window] — close the current window/tab
        var closer = target.closest('[data-close-window]');
        if (closer) {
            event.preventDefault();
            window.close();
            return;
        }

        // [data-reload] — full page reload
        var reloader = target.closest('[data-reload]');
        if (reloader) {
            event.preventDefault();
            window.location.reload();
            return;
        }

        // [data-history-back] — navigate back safely without inline onclick
        var backBtn = target.closest('[data-history-back]');
        if (backBtn) {
            event.preventDefault();
            if (window.history.length > 1) {
                window.history.back();
            } else {
                window.location.assign('/');
            }
            return;
        }

        // [data-confirm] fallback ONLY on standalone pages without #confirmModal.
        // On base.html pages, #confirmModal is the single confirmation authority.
        if (hasConfirmModal()) return;
        var confirmer = target.closest('[data-confirm]');
        if (confirmer && confirmer.tagName !== 'FORM') {
            var msg = confirmer.getAttribute('data-confirm') || 'Are you sure?';
            if (!window.confirm(msg)) {
                event.preventDefault();
                event.stopPropagation();
                event.stopImmediatePropagation();
                return;
            }
        }
    }, true);

    // ----- Submit delegation ------------------------------------------------
    document.addEventListener('submit', function (event) {
        var form = event.target;
        if (!form || form.tagName !== 'FORM') return;

        // Defer to #confirmModal when present on base.html pages.
        if (hasConfirmModal()) return;

        // [data-confirm] on a form — show confirm() before allowing submission
        if (form.hasAttribute('data-confirm')) {
            var msg = form.getAttribute('data-confirm') || 'Are you sure?';
            if (!window.confirm(msg)) {
                event.preventDefault();
                event.stopPropagation();
                event.stopImmediatePropagation();
                return;
            }
        }
    }, true);
})();
