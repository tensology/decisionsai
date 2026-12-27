/**
 * DecisionsUI — Shared Modal & UI Utility
 * Single DRY modal engine for the entire DecisionsAI web UI.
 * Handles backdrop, centered dialog, standardized close button, Escape key,
 * overlay click, and body scroll lock/restore.
 */
(function () {
    'use strict';

    var activeStack = [];

    function esc(text) {
        return String(text == null ? '' : text).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }

    function updateBodyLock() {
        var anyOpen = activeStack.length > 0;
        document.body.style.overflow = anyOpen ? 'hidden' : '';
    }

    function closeModal(id) {
        var el = document.getElementById(id);
        if (!el) return;
        var onClose = el._duiOnClose;
        el.remove();
        activeStack = activeStack.filter(function (x) { return x !== id; });
        updateBodyLock();
        if (typeof onClose === 'function') {
            try { onClose(); } catch (_) {}
        }
    }

    function openModal(opts) {
        opts = opts || {};
        var id = opts.id || ('dui-modal-' + Date.now());
        var title = opts.title || '';
        var badge = opts.badge || '';
        var size = opts.size || 'md'; // sm | md | lg | xl
        var bodyHtml = opts.bodyHtml || '';
        var footerHtml = opts.footerHtml || '';
        var closeOnBackdrop = opts.closeOnBackdrop !== false;

        closeModal(id);

        var wrap = document.createElement('div');
        wrap.id = id;
        wrap.className = 'dui-modal';
        wrap._duiOnClose = opts.onClose || null;

        wrap.innerHTML =
            '<div class="dui-modal__backdrop" data-dui-backdrop="1"></div>' +
            '<div class="dui-modal__dialog dui-modal__dialog--' + esc(size) + '" role="dialog" aria-modal="true" aria-label="' + esc(title || 'Dialog') + '">' +
                '<header class="dui-modal__header">' +
                    '<div class="dui-modal__header-left">' +
                        '<h3 class="dui-modal__title">' + esc(title) + '</h3>' +
                        (badge ? '<span class="dui-modal__badge">' + esc(badge) + '</span>' : '') +
                    '</div>' +
                    '<button type="button" class="dui-modal__close" data-dui-close="1" aria-label="Close" title="Close">&times;</button>' +
                '</header>' +
                '<div class="dui-modal__body" data-dui-body="1">' + bodyHtml + '</div>' +
                (footerHtml ? '<footer class="dui-modal__footer" data-dui-footer="1">' + footerHtml + '</footer>' : '') +
            '</div>';

        wrap.addEventListener('click', function (ev) {
            if (ev.target.closest('[data-dui-close="1"]')) {
                closeModal(id);
                return;
            }
            if (closeOnBackdrop && ev.target.getAttribute('data-dui-backdrop') === '1') {
                closeModal(id);
            }
        });

        document.body.appendChild(wrap);
        activeStack.push(id);
        updateBodyLock();

        var bodyEl = wrap.querySelector('[data-dui-body="1"]');
        return {
            id: id,
            root: wrap,
            body: bodyEl,
            footer: wrap.querySelector('[data-dui-footer="1"]'),
            close: function () { closeModal(id); },
        };
    }

    document.addEventListener('keydown', function (ev) {
        if (ev.key === 'Escape' && activeStack.length > 0) {
            closeModal(activeStack[activeStack.length - 1]);
        }
    });

    function loaderHtml(label, opts) {
        opts = opts || {};
        var text = label == null ? 'Loading...' : String(label);
        var compact = opts.compact ? ' dui-loader--compact' : '';
        var size = opts.compact ? '' : ' dui-spinner--lg';
        return '<div class="dui-loader' + compact + '" role="status" aria-live="polite">' +
            '<span class="dui-spinner' + size + '" aria-hidden="true"></span>' +
            (text ? '<span class="dui-loader__label">' + esc(text) + '</span>' : '') +
            '</div>';
    }

    function showPageLoader(label, id) {
        var el = document.getElementById(id || 'dui-page-loader');
        if (!el) return;
        if (label) {
            var lbl = el.querySelector('.dui-loader__label');
            if (lbl) lbl.textContent = String(label);
        }
        el.hidden = false;
        el.classList.remove('is-hidden');
    }

    function hidePageLoader(id) {
        var el = document.getElementById(id || 'dui-page-loader');
        if (!el) return;
        el.classList.add('is-hidden');
        window.setTimeout(function () {
            if (el.classList.contains('is-hidden')) el.hidden = true;
        }, 160);
    }

    window.DecisionsUI = {
        esc: esc,
        openModal: openModal,
        closeModal: closeModal,
        loaderHtml: loaderHtml,
        showPageLoader: showPageLoader,
        hidePageLoader: hidePageLoader,
    };
})();
