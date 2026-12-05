/* Seasonal composer accent controller (Christmas & Easter).
 * Decorates both the Agents chat composer and Development task composer without
 * blocking pointer input or changing layout metrics.
 */
(function () {
    'use strict';

    const CACHE_KEY = 'decisions_seasonal_composer_theme';
    const TARGET_SELECTORS = [
        '.chat-shell #inputContainer > .input-wrapper',
        '.chat-shell .group-input > .input-wrapper',
        '#studio-composer',
    ];

    /**
     * Anonymous Gregorian algorithm for Easter Sunday (local date).
     */
    function easterSunday(year) {
        const a = year % 19;
        const b = Math.floor(year / 100);
        const c = year % 100;
        const d = Math.floor(b / 4);
        const e = b % 4;
        const f = Math.floor((b + 8) / 25);
        const g = Math.floor((b - f + 1) / 3);
        const h = (19 * a + b - d - g + 15) % 30;
        const i = Math.floor(c / 4);
        const k = c % 4;
        const l = (32 + 2 * e + 2 * i - h - k) % 7;
        const m = Math.floor((a + 11 * h + 22 * l) / 451);
        const month = Math.floor((h + l - 7 * m + 114) / 31); // 3=March, 4=April
        const day = ((h + l - 7 * m + 114) % 31) + 1;
        return new Date(year, month - 1, day);
    }

    function resolveAutoSeason(now) {
        const date = now instanceof Date ? now : new Date();
        const year = date.getFullYear();
        const month = date.getMonth() + 1; // 1..12
        const day = date.getDate();

        // Christmas window: Dec 1 through Dec 26
        if (month === 12 && day >= 1 && day <= 26) {
            return 'christmas';
        }

        // Easter week: Palm Sunday (Easter - 7d) through Easter Monday (Easter + 1d)
        const easter = easterSunday(year);
        const todayMidnight = new Date(year, date.getMonth(), day);
        const diffDays = Math.round((todayMidnight.getTime() - easter.getTime()) / 86400000);
        if (diffDays >= -7 && diffDays <= 1) {
            return 'easter';
        }
        return 'none';
    }

    function resolveSeason(settingValue, now) {
        const mode = String(settingValue || 'auto').trim().toLowerCase();
        if (mode === 'off' || mode === 'none') return 'none';
        if (mode === 'christmas' || mode === 'easter') return mode;
        return resolveAutoSeason(now);
    }

    let _decorSeq = 0;

    function christmasMarkup(uid) {
        const hatGrad = 'xmasHatRed_' + uid;
        const iceGrad = 'xmasIceGrad_' + uid;
        return (
            '<div class="seasonal-xmas-hat">' +
                '<svg viewBox="0 0 40 34" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">' +
                    '<defs>' +
                        '<linearGradient id="' + hatGrad + '" x1="8" y1="4" x2="28" y2="26" gradientUnits="userSpaceOnUse">' +
                            '<stop offset="0%" stop-color="#ef4444"/>' +
                            '<stop offset="100%" stop-color="#b91c1c"/>' +
                        '</linearGradient>' +
                    '</defs>' +
                    '<path d="M6 25 C8 12, 18 4, 30 8 C26 11, 25 14, 33 17 L29 25 Z" fill="url(#' + hatGrad + ')"/>' +
                    '<rect x="4" y="23" width="27" height="6.5" rx="3.25" fill="#f8fafc"/>' +
                    '<circle cx="34" cy="17.5" r="3.6" fill="#f8fafc"/>' +
                '</svg>' +
            '</div>' +
            '<div class="seasonal-xmas-ice">' +
                '<svg viewBox="0 0 600 14" preserveAspectRatio="none" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">' +
                    '<defs>' +
                        '<linearGradient id="' + iceGrad + '" x1="0" y1="0" x2="0" y2="14" gradientUnits="userSpaceOnUse">' +
                            '<stop offset="0%" stop-color="#e0f2fe" stop-opacity="0.72"/>' +
                            '<stop offset="55%" stop-color="#bae6fd" stop-opacity="0.42"/>' +
                            '<stop offset="100%" stop-color="#7dd3fc" stop-opacity="0.06"/>' +
                        '</linearGradient>' +
                    '</defs>' +
                    '<path d="M0 0 H600 V2.5 C584 2.5,580 9,574 9 C568 9,565 3,550 3 C536 3,532 12,526 12 C520 12,517 3,498 3 C482 3,477 8,471 8 C465 8,462 2.5,442 2.5 C426 2.5,421 11,415 11 C409 11,406 3,384 3 C368 3,364 8.5,358 8.5 C352 8.5,349 2.5,326 2.5 C312 2.5,307 13,301 13 C295 13,292 3,268 3 C252 3,247 8.5,241 8.5 C235 8.5,232 2.5,208 2.5 C192 2.5,187 11,181 11 C175 11,172 3,148 3 C134 3,129 9,123 9 C117 9,114 2.5,90 2.5 C74 2.5,69 12,63 12 C57 12,54 3,30 3 C18 3,12 7.5,6 7.5 C2 7.5,0 3,0 2.5 Z" fill="url(#' + iceGrad + ')"/>' +
                '</svg>' +
            '</div>' +
            '<div class="seasonal-xmas-sleigh-track">' +
                '<div class="seasonal-xmas-sleigh-runner">' +
                    '<svg class="seasonal-xmas-sleigh-svg" viewBox="0 0 118 26" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">' +
                        '<!-- Lead reindeer (facing left) -->' +
                        '<g fill="#d6b28a">' +
                            '<ellipse cx="20" cy="16" rx="7.5" ry="3.6"/>' +
                            '<path d="M13 15 L10 10 L13.5 9.5 L15.5 14 Z"/>' +
                            '<ellipse cx="9.5" cy="9.5" rx="3.2" ry="2.1"/>' +
                            '<path d="M14 19 L11.5 24 M18 19 L17 24 M23 19 L25 24 M26 18.5 L28.5 23.5" stroke="#d6b28a" stroke-width="1.6" stroke-linecap="round"/>' +
                            '<path d="M11 7.8 L9.5 4.2 M11 6.2 L8.2 5.4 M12.6 7.8 L13.8 4.4 M12.6 6.2 L15 5.4" stroke="#e7d3b7" stroke-width="1.1" stroke-linecap="round"/>' +
                        '</g>' +
                        '<circle cx="6.2" cy="9.6" r="1.5" fill="#ef4444"/>' +
                        '<!-- Second reindeer -->' +
                        '<g fill="#c49a6c">' +
                            '<ellipse cx="44" cy="16.5" rx="7.2" ry="3.5"/>' +
                            '<path d="M37.5 15.5 L34.8 10.5 L38 10 L40 14.5 Z"/>' +
                            '<ellipse cx="34.2" cy="10.2" rx="3" ry="2"/>' +
                            '<path d="M38.5 19.5 L36.5 24 M42 19.5 L41 24 M47 19.5 L48.5 24 M49.5 19 L52 23.5" stroke="#c49a6c" stroke-width="1.5" stroke-linecap="round"/>' +
                            '<path d="M35.5 8.4 L34.4 5 M36.8 8.4 L38.2 5.2" stroke="#e2c7a4" stroke-width="1.05" stroke-linecap="round"/>' +
                        '</g>' +
                        '<!-- Reins -->' +
                        '<path d="M12 11.5 Q24 14 35.5 12 Q52 14.5 72 13" stroke="rgba(253,224,71,0.75)" stroke-width="1" fill="none"/>' +
                        '<!-- Santa & Sleigh -->' +
                        '<path d="M68 23.5 H108 C111 23.5, 113 21.5, 113.5 19.5" stroke="#fbbf24" stroke-width="1.8" stroke-linecap="round"/>' +
                        '<path d="M77 23.5 L78.5 20 M99 23.5 L98 20" stroke="#fbbf24" stroke-width="1.5" stroke-linecap="round"/>' +
                        '<path d="M72 13.5 C74 19, 80 20.5, 92 20.5 H104 C107 20.5, 109 18, 110 13.5 C106 14.5, 102 15, 97 14.5 H78 C75.5 14.5, 73.5 14, 72 13.5 Z" fill="#dc2626"/>' +
                        '<path d="M72.5 14 H109.5" stroke="#fde047" stroke-width="1.1" stroke-linecap="round"/>' +
                        '<!-- Gift sack -->' +
                        '<ellipse cx="99.5" cy="11.5" rx="6.2" ry="4.5" fill="#15803d"/>' +
                        '<rect x="93" y="8.5" width="4.2" height="4.2" rx="0.8" fill="#f97316"/>' +
                        '<!-- Santa -->' +
                        '<circle cx="85" cy="11.5" r="3.6" fill="#dc2626"/>' +
                        '<circle cx="84.5" cy="7.5" r="2.6" fill="#fed7aa"/>' +
                        '<path d="M82.4 8.2 C82.8 10.6, 86.2 10.6, 86.6 8.2 Z" fill="#f8fafc"/>' +
                        '<path d="M82 6.2 C83 3.2, 87.5 3, 89.2 5.4 L87.5 6.4 Z" fill="#ef4444"/>' +
                        '<circle cx="89.5" cy="5.4" r="1.1" fill="#f8fafc"/>' +
                    '</svg>' +
                '</div>' +
            '</div>'
        );
    }

    function easterMarkup() {
        return (
            '<div class="seasonal-easter-corner">' +
                '<svg viewBox="0 0 42 18" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">' +
                    '<ellipse cx="14" cy="12" rx="4.4" ry="5.6" fill="#86efac" transform="rotate(-10 14 12)"/>' +
                    '<path d="M10.5 12.2 Q14 10.5 17.5 12.2" stroke="#ffffff" stroke-width="1.2" stroke-opacity="0.7"/>' +
                    '<ellipse cx="23.5" cy="12.5" rx="4.2" ry="5.2" fill="#f9a8d4" transform="rotate(12 23.5 12.5)"/>' +
                    '<path d="M20.2 12.5 Q23.5 14 26.8 12.5" stroke="#fef08a" stroke-width="1.2" stroke-opacity="0.85"/>' +
                    '<path d="M4 17 Q7 10 9 17 M9 17 Q11 12 13 17 M25 17 Q28 10 31 17 M31 17 Q34 12 37 17" stroke="#4ade80" stroke-width="1.5" stroke-linecap="round"/>' +
                '</svg>' +
            '</div>' +
            '<div class="seasonal-easter-rim"></div>' +
            '<div class="seasonal-easter-bunny-track">' +
                '<div class="seasonal-easter-bunny-runner">' +
                    '<svg class="seasonal-easter-bunny-svg" viewBox="0 0 32 28" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">' +
                        '<!-- Ears -->' +
                        '<ellipse cx="11.5" cy="7.5" rx="2.1" ry="6.2" transform="rotate(-12 11.5 7.5)" fill="#f8fafc"/>' +
                        '<ellipse cx="11.5" cy="7.8" rx="0.95" ry="4.2" transform="rotate(-12 11.5 7.8)" fill="#f9a8d4"/>' +
                        '<ellipse cx="15.2" cy="7.2" rx="2" ry="5.8" transform="rotate(6 15.2 7.2)" fill="#e2e8f0"/>' +
                        '<!-- Head & Body -->' +
                        '<ellipse cx="18.5" cy="19.2" rx="7.2" ry="5.2" fill="#f8fafc"/>' +
                        '<circle cx="11.5" cy="15.4" r="4.4" fill="#f8fafc"/>' +
                        '<circle cx="9.6" cy="14.7" r="0.95" fill="#1e293b"/>' +
                        '<circle cx="7.4" cy="16.1" r="0.85" fill="#f472b6"/>' +
                        '<!-- Cotton tail & paws -->' +
                        '<circle cx="26.2" cy="18.6" r="2.6" fill="#ffffff"/>' +
                        '<ellipse cx="13.5" cy="24.2" rx="2.6" ry="1.5" fill="#e2e8f0"/>' +
                        '<ellipse cx="21.5" cy="24.2" rx="3" ry="1.6" fill="#f8fafc"/>' +
                    '</svg>' +
                '</div>' +
            '</div>'
        );
    }

    function applySeason(season) {
        const active = season === 'christmas' || season === 'easter' ? season : 'none';
        const hosts = document.querySelectorAll(TARGET_SELECTORS.join(', '));
        hosts.forEach((host) => {
            const existing = host.querySelector(':scope > .seasonal-composer-decor');
            if (active === 'none') {
                if (existing) existing.remove();
                host.classList.remove('seasonal-composer-host');
                return;
            }
            host.classList.add('seasonal-composer-host');
            if (existing && existing.dataset.season === active) {
                return;
            }
            if (existing) existing.remove();
            const layer = document.createElement('div');
            layer.className = 'seasonal-composer-decor';
            layer.dataset.season = active;
            layer.setAttribute('aria-hidden', 'true');
            const uid = ++_decorSeq;
            layer.innerHTML = active === 'christmas' ? christmasMarkup(uid) : easterMarkup();
            host.appendChild(layer);
        });
    }

    async function refresh(options) {
        const skipFetch = Boolean(options && options.skipFetch);
        let cachedMode = 'auto';
        try {
            cachedMode = sessionStorage.getItem(CACHE_KEY) || 'auto';
        } catch {
            cachedMode = 'auto';
        }
        applySeason(resolveSeason(cachedMode));
        if (skipFetch) return;
        try {
            const resp = await fetch('/api/general', { cache: 'no-store' });
            if (!resp.ok) return;
            const data = await resp.json();
            const mode = String((data && data.seasonal_composer_theme) || 'auto');
            try {
                sessionStorage.setItem(CACHE_KEY, mode);
            } catch {
                // ignore storage errors
            }
            applySeason(resolveSeason(mode));
        } catch {
            // Keep auto season on transient offline/startup states.
        }
    }

    function init() {
        refresh();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }

    window.DecisionsSeasonalComposer = {
        refresh,
        applySeason,
        resolveAutoSeason,
        resolveSeason,
        easterSunday,
    };
})();
