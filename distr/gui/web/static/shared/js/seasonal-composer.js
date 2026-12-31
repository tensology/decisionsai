/* Seasonal composer accent controller (Christmas, New Year's, Valentine's, Easter, Spring, Heritage, Halloween).
 * Decorates both the Agents chat composer and Development task composer without
 * blocking pointer input or changing layout metrics.
 */
(function () {
    'use strict';

    const CACHE_KEY = 'decisions_seasonal_composer_theme';
    const VALID_SEASONS = new Set([
        'christmas',
        'new_year',
        'valentine',
        'easter',
        'spring',
        'heritage',
        'halloween',
    ]);
    const TARGET_SELECTORS = [
        '.chat-shell #inputContainer > .input-wrapper',
        '.chat-shell .group-input > .input-wrapper',
        '#studio-composer',
        '#plan-language',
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

        // Christmas: Dec 1 through Dec 26
        if (month === 12 && day >= 1 && day <= 26) {
            return 'christmas';
        }
        // New Year's: Dec 27 through Jan 2
        if ((month === 12 && day >= 27) || (month === 1 && day <= 2)) {
            return 'new_year';
        }
        // Valentine's Day: Feb 12 through Feb 15
        if (month === 2 && day >= 12 && day <= 15) {
            return 'valentine';
        }
        // Easter week: Palm Sunday (Easter - 7d) through Easter Monday (Easter + 1d)
        const easter = easterSunday(year);
        const todayMidnight = new Date(year, date.getMonth(), day);
        const diffDays = Math.round((todayMidnight.getTime() - easter.getTime()) / 86400000);
        if (diffDays >= -7 && diffDays <= 1) {
            return 'easter';
        }
        // Spring Day (South Africa): Sep 1 through Sep 7
        if (month === 9 && day >= 1 && day <= 7) {
            return 'spring';
        }
        // Heritage Day / Braai Day (South Africa): Sep 23 through Sep 25
        if (month === 9 && day >= 23 && day <= 25) {
            return 'heritage';
        }
        // Halloween: Oct 25 through Oct 31
        if (month === 10 && day >= 25 && day <= 31) {
            return 'halloween';
        }
        return 'none';
    }

    function resolveSeason(settingValue, now) {
        const mode = String(settingValue || 'auto').trim().toLowerCase();
        if (mode === 'off' || mode === 'none') return 'none';
        if (VALID_SEASONS.has(mode)) return mode;
        return resolveAutoSeason(now);
    }

    let _decorSeq = 0;

    function christmasMarkup(uid) {
        const hatMain = 'xmasHatMain_' + uid;
        const hatFold = 'xmasHatFold_' + uid;
        const snowCap = 'xmasSnowCap_' + uid;
        const flakes = [
            { x: '6%', sz: '2px', dur: '5.8s', del: '-0.6s', dx: '-8px', op: '0.7' },
            { x: '14%', sz: '3px', dur: '4.9s', del: '-2.1s', dx: '-12px', op: '0.88' },
            { x: '23%', sz: '1.8px', dur: '6.4s', del: '-3.8s', dx: '-6px', op: '0.62' },
            { x: '31%', sz: '2.5px', dur: '5.2s', del: '-1.3s', dx: '-10px', op: '0.82' },
            { x: '40%', sz: '2px', dur: '6.1s', del: '-4.2s', dx: '-9px', op: '0.72' },
            { x: '49%', sz: '3px', dur: '4.7s', del: '-0.9s', dx: '-14px', op: '0.9' },
            { x: '58%', sz: '2px', dur: '5.9s', del: '-2.9s', dx: '-7px', op: '0.68' },
            { x: '66%', sz: '2.6px', dur: '5.1s', del: '-1.8s', dx: '-11px', op: '0.84' },
            { x: '74%', sz: '1.8px', dur: '6.5s', del: '-4.7s', dx: '-6px', op: '0.65' },
            { x: '82%', sz: '2.8px', dur: '4.8s', del: '-2.4s', dx: '-12px', op: '0.88' },
            { x: '90%', sz: '2.2px', dur: '5.6s', del: '-0.3s', dx: '-9px', op: '0.78' },
            { x: '95%', sz: '2.5px', dur: '5.3s', del: '-3.3s', dx: '-10px', op: '0.8' },
        ]
            .map(
                (f) =>
                    '<span class="seasonal-flake" style="--x:' + f.x + ';--sz:' + f.sz + ';--dur:' + f.dur + ';--del:' + f.del + ';--dx:' + f.dx + ';--op:' + f.op + '"></span>'
            )
            .join('');

        return (
            /* Inner corner frost crystals + soft mist clipped neatly inside composer border */
            '<div class="seasonal-inner-clip">' +
                '<div class="seasonal-frost-mist"></div>' +
                '<svg class="seasonal-frost-crystals-br" viewBox="0 0 260 120" preserveAspectRatio="xMaxYMin slice" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                    '<defs>' +
                        '<filter id="' + uid + '-rime-r" x="0%" y="0%" width="100%" height="100%">' +
                            '<feTurbulence type="fractalNoise" baseFrequency="0.92" numOctaves="3" seed="7" result="noise"/>' +
                            '<feColorMatrix type="matrix" values="0 0 0 0 0.88  0 0 0 0 0.95  0 0 0 0 1  0 0 0 5.2 -3.15" in="noise" result="crystals"/>' +
                        '</filter>' +
                        '<radialGradient id="' + uid + '-mask-r-grad" cx="96%" cy="14%" r="72%" fx="98%" fy="10%">' +
                            '<stop offset="0%" stop-color="#ffffff" stop-opacity="0.95"/>' +
                            '<stop offset="32%" stop-color="#ffffff" stop-opacity="0.58"/>' +
                            '<stop offset="68%" stop-color="#ffffff" stop-opacity="0.16"/>' +
                            '<stop offset="100%" stop-color="#ffffff" stop-opacity="0"/>' +
                        '</radialGradient>' +
                        '<radialGradient id="' + uid + '-mask-r2-grad" cx="98%" cy="88%" r="48%">' +
                            '<stop offset="0%" stop-color="#ffffff" stop-opacity="0.55"/>' +
                            '<stop offset="60%" stop-color="#ffffff" stop-opacity="0.12"/>' +
                            '<stop offset="100%" stop-color="#ffffff" stop-opacity="0"/>' +
                        '</radialGradient>' +
                        '<mask id="' + uid + '-mask-r">' +
                            '<rect width="260" height="120" fill="url(#' + uid + '-mask-r-grad)"/>' +
                            '<rect width="260" height="120" fill="url(#' + uid + '-mask-r2-grad)"/>' +
                        '</mask>' +
                    '</defs>' +
                    '<rect width="260" height="120" filter="url(#' + uid + '-rime-r)" mask="url(#' + uid + '-mask-r)" opacity="0.62"/>' +
                    '<g stroke="#e0f2fe" stroke-linecap="round" mask="url(#' + uid + '-mask-r)">' +
                        /* Top-right corner dense branching frost dendrites */
                        '<path d="M260 0 L226 36 M246 15 L234 9 M242 19 L251 28 M236 25 L224 22 M231 30 L236 42" stroke-width="0.7" opacity="0.58"/>' +
                        '<path d="M260 12 L210 56 M244 26 L232 18 M238 31 L246 42 M228 40 L216 36 M222 45 L227 56 M252 19 L246 10" stroke-width="0.6" opacity="0.48"/>' +
                        '<path d="M248 0 L220 22 M238 8 L230 2 M232 13 L236 23 M226 17 L216 14" stroke-width="0.55" opacity="0.52"/>' +
                        '<path d="M226 0 L206 18 M218 7 L210 4 M214 11 L219 20" stroke-width="0.5" opacity="0.4"/>' +
                        '<path d="M202 0 L188 16 M196 7 L190 5 M193 10 L198 18" stroke-width="0.45" opacity="0.32"/>' +
                        '<path d="M178 0 L169 12 M174 5 L168 4 M172 8 L176 14" stroke-width="0.45" opacity="0.24"/>' +
                        /* Right-edge creeping frost ferns */
                        '<path d="M260 34 L222 68 M248 45 L238 40 M242 50 L248 61 M234 57 L224 55" stroke-width="0.55" opacity="0.44"/>' +
                        '<path d="M260 58 L232 82 M250 67 L240 62 M244 72 L249 82" stroke-width="0.5" opacity="0.38"/>' +
                        '<path d="M260 84 L236 104 M252 91 L244 86 M246 96 L250 106" stroke-width="0.5" opacity="0.34"/>' +
                        '<path d="M260 108 L232 120 M248 113 L242 106 M240 116 L235 110" stroke-width="0.55" opacity="0.36"/>' +
                        /* Fine secondary ice cross-veins */
                        '<path d="M258 4 L240 44 M252 18 L260 22 M246 30 L234 29 M258 26 L230 10 M246 19 L248 8" stroke-width="0.45" opacity="0.42"/>' +
                    '</g>' +
                '</svg>' +
                '<svg class="seasonal-frost-crystals-bl" viewBox="0 0 180 100" preserveAspectRatio="xMinYMax slice" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                    '<defs>' +
                        '<filter id="' + uid + '-rime-l" x="0%" y="0%" width="100%" height="100%">' +
                            '<feTurbulence type="fractalNoise" baseFrequency="0.92" numOctaves="3" seed="13" result="noise"/>' +
                            '<feColorMatrix type="matrix" values="0 0 0 0 0.88  0 0 0 0 0.95  0 0 0 0 1  0 0 0 5.0 -3.2" in="noise" result="crystals"/>' +
                        '</filter>' +
                        '<radialGradient id="' + uid + '-mask-l-grad" cx="4%" cy="92%" r="68%">' +
                            '<stop offset="0%" stop-color="#ffffff" stop-opacity="0.88"/>' +
                            '<stop offset="38%" stop-color="#ffffff" stop-opacity="0.42"/>' +
                            '<stop offset="76%" stop-color="#ffffff" stop-opacity="0.08"/>' +
                            '<stop offset="100%" stop-color="#ffffff" stop-opacity="0"/>' +
                        '</radialGradient>' +
                        '<mask id="' + uid + '-mask-l">' +
                            '<rect width="180" height="100" fill="url(#' + uid + '-mask-l-grad)"/>' +
                        '</mask>' +
                    '</defs>' +
                    '<rect width="180" height="100" filter="url(#' + uid + '-rime-l)" mask="url(#' + uid + '-mask-l)" opacity="0.52"/>' +
                    '<g stroke="#e0f2fe" stroke-linecap="round" mask="url(#' + uid + '-mask-l)">' +
                        '<path d="M0 100 L38 66 M14 87 L24 91 M20 82 L15 72 M28 75 L38 77" stroke-width="0.65" opacity="0.48"/>' +
                        '<path d="M0 78 L32 54 M12 69 L20 74 M18 64 L14 55" stroke-width="0.55" opacity="0.38"/>' +
                        '<path d="M18 100 L56 80 M32 93 L38 84 M42 87 L50 92" stroke-width="0.55" opacity="0.36"/>' +
                        '<path d="M0 100 L18 58 M7 84 L1 78 M12 73 L21 75" stroke-width="0.5" opacity="0.42"/>' +
                    '</g>' +
                '</svg>' +
            '</div>' +

            /* Flipped & angled Santa hat with clearly attached drooping red tail -> pom-pom on left */
            '<div class="seasonal-xmas-hat">' +
                '<svg viewBox="0 0 46 38" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                    '<defs>' +
                        '<linearGradient id="' + hatMain + '" x1="12" y1="4" x2="36" y2="28" gradientUnits="userSpaceOnUse">' +
                            '<stop offset="0%" stop-color="#f87171"/>' +
                            '<stop offset="35%" stop-color="#ef4444"/>' +
                            '<stop offset="100%" stop-color="#991b1b"/>' +
                        '</linearGradient>' +
                        '<linearGradient id="' + hatFold + '" x1="5" y1="10" x2="22" y2="24" gradientUnits="userSpaceOnUse">' +
                            '<stop offset="0%" stop-color="#dc2626"/>' +
                            '<stop offset="100%" stop-color="#7f1d1d"/>' +
                        '</linearGradient>' +
                    '</defs>' +
                    /* Main red crown curving up and arching over to the left */
                    '<path d="M13 27 C15 14, 24 5, 34 9 C38 11, 40 18, 39 27 Z" fill="url(#' + hatMain + ')"/>' +
                    /* Clearly visible drooping red fabric tail connecting crown to the left pom-pom */
                    '<path d="M27 8 C19 6, 11 10, 7 18 C9.5 21, 13.5 20.5, 16.5 17 C19.5 13.5, 22.5 13, 25 14.5 Z" fill="url(#' + hatFold + ')"/>' +
                    /* Subtle highlight along upper red ridge */
                    '<path d="M17 11.5 C21 8.5, 28 8, 33 10.5" stroke="#fecaca" stroke-opacity="0.45" stroke-width="1.3" stroke-linecap="round"/>' +
                    /* White fluffy fur cuff */
                    '<rect x="10.5" y="25.5" width="31" height="7" rx="3.5" fill="#f8fafc"/>' +
                    '<path d="M13 30.8 H39" stroke="#cbd5e1" stroke-width="1.2" stroke-linecap="round"/>' +
                    /* Fluffy white pom-pom clearly attached to the red tail tip */
                    '<circle cx="6.5" cy="19.5" r="4.3" fill="#f8fafc"/>' +
                    '<circle cx="5.4" cy="18.3" r="1.4" fill="#ffffff"/>' +
                '</svg>' +
            '</div>' +

            /* Crisp snow ridge resting ABOVE the top border (never protruding downward into input) */
            '<div class="seasonal-xmas-snowcap">' +
                '<svg viewBox="0 0 600 8" preserveAspectRatio="none" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                    '<defs>' +
                        '<linearGradient id="' + snowCap + '" x1="0" y1="0" x2="0" y2="8" gradientUnits="userSpaceOnUse">' +
                            '<stop offset="0%" stop-color="#f8fafc" stop-opacity="0.95"/>' +
                            '<stop offset="55%" stop-color="#e0f2fe" stop-opacity="0.72"/>' +
                            '<stop offset="100%" stop-color="#bae6fd" stop-opacity="0.18"/>' +
                        '</linearGradient>' +
                    '</defs>' +
                    '<path d="M0 7 C14 4.2, 34 3.5, 58 5.2 C82 6.4, 108 2.4, 142 3.4 C176 4.4, 206 5.6, 238 3.2 C272 1.8, 306 5.4, 342 4.6 C378 3.6, 412 1.8, 448 3.6 C484 5.4, 520 2.6, 556 3.8 C576 4.4, 590 5.4, 600 7 L600 7.6 L0 7.6 Z" fill="url(#' + snowCap + ')"/>' +
                '</svg>' +
            '</div>' +

            /* Gentle drifting snow */
            '<div class="seasonal-xmas-snowfall">' + flakes + '</div>' +

            /* Santa & animated galloping reindeer gliding right-to-left */
            '<div class="seasonal-xmas-sleigh-track">' +
                '<div class="seasonal-xmas-sleigh-runner">' +
                    '<svg class="seasonal-xmas-sleigh-svg" viewBox="0 0 124 28" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                        /* Lead reindeer (Rudolph) with articulated legs */
                        '<g class="reindeer-one">' +
                            '<g class="reindeer-leg-front" stroke="#d6b28a" stroke-width="1.6" stroke-linecap="round">' +
                                '<path d="M15 19.5 L12.5 25.5"/><path d="M18.5 19.5 L17.5 25.5"/>' +
                            '</g>' +
                            '<g class="reindeer-leg-back" stroke="#d6b28a" stroke-width="1.6" stroke-linecap="round">' +
                                '<path d="M24 19.5 L26 25.5"/><path d="M27 19 L29.5 25"/>' +
                            '</g>' +
                            '<g fill="#d6b28a">' +
                                '<ellipse cx="21" cy="16.5" rx="7.6" ry="3.7"/>' +
                                '<path d="M14 15.5 L11 10.2 L14.5 9.8 L16.5 14.5 Z"/>' +
                                '<ellipse cx="10.2" cy="9.8" rx="3.3" ry="2.2"/>' +
                                '<path d="M11.8 8 L10.2 4.2 M11.8 6.4 L8.8 5.5 M13.4 8 L14.7 4.4 M13.4 6.4 L16 5.5" stroke="#efe2cd" stroke-width="1.15" stroke-linecap="round"/>' +
                            '</g>' +
                            '<circle class="rudolph-glow" cx="6.8" cy="10" r="3" fill="#ef4444" opacity="0.45"/>' +
                            '<circle cx="6.8" cy="10" r="1.45" fill="#f87171"/>' +
                        '</g>' +
                        /* Second reindeer with staggered articulated legs */
                        '<g class="reindeer-two">' +
                            '<g class="reindeer-leg-front" stroke="#c49a6c" stroke-width="1.5" stroke-linecap="round">' +
                                '<path d="M40.5 20 L38.5 25.5"/><path d="M44 20 L43 25.5"/>' +
                            '</g>' +
                            '<g class="reindeer-leg-back" stroke="#c49a6c" stroke-width="1.5" stroke-linecap="round">' +
                                '<path d="M49 20 L51 25.5"/><path d="M51.5 19.5 L54 25"/>' +
                            '</g>' +
                            '<g fill="#c49a6c">' +
                                '<ellipse cx="46" cy="17" rx="7.3" ry="3.6"/>' +
                                '<path d="M39.5 16 L36.8 11 L40 10.5 L42 15 Z"/>' +
                                '<ellipse cx="36.2" cy="10.6" rx="3.1" ry="2.1"/>' +
                                '<path d="M37.5 8.8 L36.3 5.2 M38.8 8.8 L40.3 5.4" stroke="#e7d3b7" stroke-width="1.1" stroke-linecap="round"/>' +
                            '</g>' +
                        '</g>' +
                        /* Golden reins */
                        '<path d="M13 12 Q25 14.5 37.5 12.5 Q54 15 75 13.5" stroke="rgba(253,224,71,0.8)" stroke-width="1" fill="none"/>' +
                        /* Sleigh & runners */
                        '<path d="M71 24.5 H112 C115 24.5, 117 22.5, 117.5 20.5" stroke="#fbbf24" stroke-width="1.8" stroke-linecap="round"/>' +
                        '<path d="M80 24.5 L81.5 21 M103 24.5 L102 21" stroke="#fbbf24" stroke-width="1.5" stroke-linecap="round"/>' +
                        '<path d="M75 14 C77 19.5, 83 21.5, 95 21.5 H108 C111 21.5, 113 19, 114 14 C110 15, 106 15.5, 101 15 H81 C78.5 15, 76.5 14.5, 75 14 Z" fill="#dc2626"/>' +
                        '<path d="M75.5 14.5 H113.5" stroke="#fde047" stroke-width="1.15" stroke-linecap="round"/>' +
                        /* Gift sack */
                        '<ellipse cx="103.5" cy="12" rx="6.2" ry="4.5" fill="#15803d"/>' +
                        '<rect x="97" y="9" width="4.4" height="4.4" rx="0.8" fill="#f97316"/>' +
                        /* Santa with fluttering hat tail */
                        '<circle cx="88.5" cy="12" r="3.7" fill="#dc2626"/>' +
                        '<circle cx="88" cy="7.9" r="2.7" fill="#fed7aa"/>' +
                        '<path d="M85.8 8.6 C86.3 11.1, 89.7 11.1, 90.2 8.6 Z" fill="#f8fafc"/>' +
                        '<g class="santa-hat-flutter">' +
                            '<path d="M85.3 6.5 C86.4 3.2, 90.8 2.8, 93.8 5.2 C92.4 6.2, 91.2 6.8, 89.5 6.8 Z" fill="#ef4444"/>' +
                            '<rect x="85" y="5.8" width="5.6" height="1.5" rx="0.75" fill="#f8fafc"/>' +
                            '<circle cx="94.3" cy="5.2" r="1.35" fill="#f8fafc"/>' +
                        '</g>' +
                    '</svg>' +
                '</div>' +
            '</div>'
        );
    }

    function bunnyGroup(cls, tx, ty, sc) {
        return (
            '<g transform="translate(' + tx + ' ' + ty + ') scale(' + sc + ')">' +
                '<g class="bunny-unit ' + cls + '">' +
                    /* Back ear */
                    '<g class="bunny-ear-back">' +
                        '<ellipse cx="14.5" cy="7.2" rx="2.1" ry="6" transform="rotate(8 14.5 7.2)" fill="#cbd5e1"/>' +
                    '</g>' +
                    /* Front ear with pink inner */
                    '<g class="bunny-ear-front">' +
                        '<ellipse cx="10.8" cy="7.4" rx="2.2" ry="6.4" transform="rotate(-12 10.8 7.4)" fill="#f8fafc"/>' +
                        '<ellipse cx="10.8" cy="7.7" rx="1" ry="4.4" transform="rotate(-12 10.8 7.7)" fill="#f9a8d4"/>' +
                    '</g>' +
                    /* Articulated paws */
                    '<g class="bunny-paw-front">' +
                        '<ellipse cx="12.8" cy="23.8" rx="2.8" ry="1.6" fill="#e2e8f0"/>' +
                    '</g>' +
                    '<g class="bunny-paw-back">' +
                        '<ellipse cx="21.4" cy="23.6" rx="3.4" ry="1.8" fill="#f8fafc"/>' +
                    '</g>' +
                    /* Body, head, eye, pink nose, fluffy tail */
                    '<ellipse cx="18.2" cy="18.8" rx="7.2" ry="5.1" fill="#f8fafc"/>' +
                    '<circle cx="11.2" cy="15.2" r="4.4" fill="#f8fafc"/>' +
                    '<circle cx="9.3" cy="14.5" r="0.95" fill="#0f172a"/>' +
                    '<circle cx="9.0" cy="14.2" r="0.3" fill="#ffffff"/>' +
                    '<circle cx="7.1" cy="15.8" r="0.85" fill="#f472b6"/>' +
                    '<circle cx="25.8" cy="18.2" r="2.7" fill="#ffffff"/>' +
                '</g>' +
            '</g>'
        );
    }

    function easterMarkup() {
        return (
            '<div class="seasonal-inner-clip"><div class="seasonal-easter-mist"></div></div>' +
            /* Three crisp colorful pastel Easter eggs nestled on top-left corner */
            '<div class="seasonal-easter-corner">' +
                '<svg viewBox="0 0 48 24" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                    /* Left mint egg */
                    '<g transform="rotate(-14 12 15)">' +
                        '<ellipse cx="12" cy="15" rx="4.7" ry="6.2" fill="#86efac"/>' +
                        '<path d="M7.8 14.6 L10 13.1 L12 14.8 L14 13.1 L16.2 14.6" stroke="#ffffff" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round" opacity="0.85"/>' +
                    '</g>' +
                    /* Center buttercup egg (slightly taller) */
                    '<g>' +
                        '<ellipse cx="22.5" cy="13.5" rx="5.1" ry="6.8" fill="#fde047"/>' +
                        '<path d="M17.8 13.5 Q22.5 11.2 27.2 13.5" stroke="#f97316" stroke-width="1.25" opacity="0.75"/>' +
                        '<circle cx="20.5" cy="16.2" r="0.9" fill="#ffffff" opacity="0.85"/>' +
                        '<circle cx="24.5" cy="16.2" r="0.9" fill="#ffffff" opacity="0.85"/>' +
                    '</g>' +
                    /* Right rose-pink egg */
                    '<g transform="rotate(14 33 15.2)">' +
                        '<ellipse cx="33" cy="15.2" rx="4.6" ry="6" fill="#f9a8d4"/>' +
                        '<path d="M28.8 15.2 Q33 17.2 37.2 15.2" stroke="#c084fc" stroke-width="1.25" opacity="0.85"/>' +
                        '<circle cx="33" cy="12.2" r="1" fill="#fef08a"/>' +
                    '</g>' +
                    /* Crisp spring grass blades */
                    '<path d="M3 22 Q6 14 9 22 M9 22 Q11 16 14 22 M17 22 Q20 15 23 22 M26 22 Q29 16 32 22 M35 22 Q38 14 42 22" stroke="#4ade80" stroke-width="1.6" stroke-linecap="round"/>' +
                '</svg>' +
            '</div>' +
            '<div class="seasonal-easter-rim"></div>' +
            /* Mama bunny + two baby bunnies hopping across with flopping ears */
            '<div class="seasonal-easter-bunny-track">' +
                '<div class="seasonal-easter-bunny-runner">' +
                    '<svg class="seasonal-bunny-family" viewBox="0 0 100 28" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                        bunnyGroup('bunny-mama', 2, 1, 1) +
                        bunnyGroup('bunny-baby-1', 39, 8.5, 0.7) +
                        bunnyGroup('bunny-baby-2', 66, 12.2, 0.56) +
                    '</svg>' +
                '</div>' +
            '</div>'
        );
    }

    function fireworkSvg(colorA, colorB) {
        return (
            '<svg viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                '<g stroke="' + colorA + '" stroke-width="1.4" stroke-linecap="round">' +
                    '<path d="M16 3 V9 M16 23 V29 M3 16 H9 M23 16 H29"/>' +
                    '<path d="M6.8 6.8 L11 11 M21 21 L25.2 25.2 M25.2 6.8 L21 11 M11 21 L6.8 25.2"/>' +
                '</g>' +
                '<g stroke="' + colorB + '" stroke-width="1.1" stroke-linecap="round" opacity="0.9">' +
                    '<path d="M11 4.5 L13.2 9.8 M21 4.5 L18.8 9.8 M4.5 11 L9.8 13.2 M27.5 11 L22.2 13.2"/>' +
                    '<path d="M11 27.5 L13.2 22.2 M21 27.5 L18.8 22.2 M4.5 21 L9.8 18.8 M27.5 21 L22.2 18.8"/>' +
                '</g>' +
                '<circle cx="16" cy="16" r="2.2" fill="#ffffff"/>' +
            '</svg>'
        );
    }

    function newYearMarkup() {
        const bursts = [
            { x: '16%', y: '3px', sz: '28px', dur: '3.4s', del: '-0.4s', a: '#fde047', b: '#f97316' },
            { x: '44%', y: '1px', sz: '30px', dur: '4.1s', del: '-1.9s', a: '#38bdf8', b: '#e0f2fe' },
            { x: '70%', y: '4px', sz: '26px', dur: '3.7s', del: '-2.8s', a: '#f472b6', b: '#fde047' },
            { x: '88%', y: '2px', sz: '28px', dur: '4.4s', del: '-0.9s', a: '#c084fc', b: '#38bdf8' },
        ]
            .map(
                (fw) =>
                    '<div class="seasonal-fw-burst" style="--x:' + fw.x + ';--y:' + fw.y + ';--sz:' + fw.sz + ';--dur:' + fw.dur + ';--del:' + fw.del + '">' +
                        fireworkSvg(fw.a, fw.b) +
                    '</div>'
            )
            .join('');

        const sparks = [
            { x: '8%', y: '22px', dur: '2.1s', del: '-0.3s', c: '#fde047' },
            { x: '28%', y: '14px', dur: '2.6s', del: '-1.2s', c: '#38bdf8' },
            { x: '36%', y: '24px', dur: '1.9s', del: '-0.8s', c: '#f472b6' },
            { x: '58%', y: '18px', dur: '2.4s', del: '-1.7s', c: '#fde047' },
            { x: '63%', y: '8px', dur: '2.2s', del: '-0.5s', c: '#c084fc' },
            { x: '81%', y: '20px', dur: '2.5s', del: '-1.4s', c: '#fb923c' },
            { x: '94%', y: '14px', dur: '2.0s', del: '-0.6s', c: '#fde047' },
        ]
            .map(
                (s) =>
                    '<span class="seasonal-spark" style="--x:' + s.x + ';--y:' + s.y + ';--dur:' + s.dur + ';--del:' + s.del + ';--c:' + s.c + '"></span>'
            )
            .join('');

        return (
            '<div class="seasonal-inner-clip">' +
                '<div class="seasonal-ny-mist"></div>' +
            '</div>' +
            '<div class="seasonal-ny-corner">' +
                '<div class="seasonal-ny-corner-burst">' + fireworkSvg('#fde047', '#f472b6') + '</div>' +
            '</div>' +
            '<div class="seasonal-ny-rim"></div>' +
            '<div class="seasonal-ny-sky">' + bursts + sparks + '</div>'
        );
    }

    function halloweenMarkup(uid) {
        const pGrad = 'hwPump_' + uid;
        return (
            '<div class="seasonal-inner-clip">' +
                '<div class="seasonal-hw-mist"></div>' +
                '<svg class="seasonal-hw-web" viewBox="0 0 110 82" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                    '<g stroke="#e9d5ff" stroke-width="0.65" opacity="0.45">' +
                        '<path d="M110 82 L110 4 M110 82 L68 12 M110 82 L32 36 M110 82 L10 82"/>' +
                        '<path d="M110 62 Q96 63 89 72 Q84 77 84 82"/>' +
                        '<path d="M110 42 Q86 45 73 61 Q64 70 63 82"/>' +
                        '<path d="M110 22 Q74 28 54 50 Q42 64 40 82"/>' +
                    '</g>' +
                '</svg>' +
            '</div>' +
            /* Carved glowing jack-o'-lantern on top-left corner */
            '<div class="seasonal-hw-corner">' +
                '<svg viewBox="0 0 36 34" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                    '<defs>' +
                        '<linearGradient id="' + pGrad + '" x1="6" y1="8" x2="30" y2="30" gradientUnits="userSpaceOnUse">' +
                            '<stop offset="0%" stop-color="#fb923c"/>' +
                            '<stop offset="100%" stop-color="#c2410c"/>' +
                        '</linearGradient>' +
                    '</defs>' +
                    '<path d="M17.5 9 C17.5 5.5, 20 3.5, 22.5 4.2" stroke="#4ade80" stroke-width="2.3" stroke-linecap="round"/>' +
                    '<ellipse cx="18" cy="20" rx="13" ry="10.5" fill="url(#' + pGrad + ')"/>' +
                    '<ellipse cx="18" cy="20" rx="7.5" ry="10.4" stroke="#9a3412" stroke-opacity="0.45" stroke-width="1"/>' +
                    '<g class="pumpkin-glow" fill="#fef08a">' +
                        '<path d="M11.2 18.2 L14.5 14.8 L15.8 18.4 Z"/>' +
                        '<path d="M24.8 18.2 L21.5 14.8 L20.2 18.4 Z"/>' +
                        '<path d="M11.2 22.4 C13.5 25.8, 22.5 25.8, 24.8 22.4 L22.5 23.2 L20.5 22 L18 23.4 L15.5 22 L13.5 23.2 Z"/>' +
                    '</g>' +
                '</svg>' +
            '</div>' +
            '<div class="seasonal-hw-rim"></div>' +
            /* Floating ghost + two flapping bats */
            '<div class="seasonal-hw-track">' +
                '<div class="seasonal-hw-runner">' +
                    '<svg class="seasonal-hw-flock" viewBox="0 0 92 28" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                        '<g class="hw-ghost">' +
                            '<path d="M14 23 V13 C14 7.8, 17.8 4.5, 22 4.5 C26.2 4.5, 30 7.8, 30 13 V23 L27.3 20.6 L24.6 23 L22 20.6 L19.4 23 L16.7 20.6 Z" fill="#f8fafc"/>' +
                            '<circle cx="19.3" cy="12.2" r="1.4" fill="#0f172a"/>' +
                            '<circle cx="24.2" cy="12.2" r="1.4" fill="#0f172a"/>' +
                            '<ellipse cx="21.7" cy="15.8" rx="1.4" ry="1.8" fill="#1e293b"/>' +
                        '</g>' +
                        '<g class="bat-one" transform="translate(45 5)">' +
                            '<path class="bat-wing-l" d="M8 7 C5 2, 1 3, 0 7 C2.5 6.5, 4.5 7.5, 6 9 Z" fill="#cbd5e1"/>' +
                            '<path class="bat-wing-r" d="M12 7 C15 2, 19 3, 20 7 C17.5 6.5, 15.5 7.5, 14 9 Z" fill="#cbd5e1"/>' +
                            '<ellipse cx="10" cy="7.5" rx="2.3" ry="2.6" fill="#e2e8f0"/>' +
                        '</g>' +
                        '<g class="bat-two" transform="translate(69 11) scale(0.82)">' +
                            '<path class="bat-wing-l" d="M8 7 C5 2, 1 3, 0 7 C2.5 6.5, 4.5 7.5, 6 9 Z" fill="#a78bfa"/>' +
                            '<path class="bat-wing-r" d="M12 7 C15 2, 19 3, 20 7 C17.5 6.5, 15.5 7.5, 14 9 Z" fill="#a78bfa"/>' +
                            '<ellipse cx="10" cy="7.5" rx="2.3" ry="2.6" fill="#ddd6fe"/>' +
                        '</g>' +
                    '</svg>' +
                '</div>' +
            '</div>'
        );
    }

    function heartSvg(fill) {
        return (
            '<svg viewBox="0 0 16 16" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                '<path d="M8 14 C8 14, 2 9.8, 2 5.7 C2 3.6, 3.6 2, 5.5 2 C6.7 2, 7.6 2.6, 8 3.5 C8.4 2.6, 9.3 2, 10.5 2 C12.4 2, 14 3.6, 14 5.7 C14 9.8, 8 14, 8 14 Z" fill="' + fill + '"/>' +
            '</svg>'
        );
    }

    function valentineMarkup() {
        const hearts = [
            { x: '12%', sz: '10px', dur: '4.6s', del: '-0.5s', dx: '8px', c: '#fb7185' },
            { x: '29%', sz: '12px', dur: '5.2s', del: '-2.1s', dx: '-9px', c: '#f43f5e' },
            { x: '48%', sz: '9px', dur: '4.3s', del: '-1.3s', dx: '10px', c: '#f9a8d4' },
            { x: '67%', sz: '11px', dur: '4.9s', del: '-3.0s', dx: '-7px', c: '#fb7185' },
            { x: '84%', sz: '12px', dur: '4.5s', del: '-0.9s', dx: '6px', c: '#f43f5e' },
        ]
            .map(
                (h) =>
                    '<div class="seasonal-float-heart" style="--x:' + h.x + ';--sz:' + h.sz + ';--dur:' + h.dur + ';--del:' + h.del + ';--dx:' + h.dx + '">' +
                        heartSvg(h.c) +
                    '</div>'
            )
            .join('');
        return (
            '<div class="seasonal-inner-clip"><div class="seasonal-val-mist"></div></div>' +
            '<div class="seasonal-val-corner">' +
                '<svg viewBox="0 0 36 30" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                    '<g transform="translate(0 3) rotate(-12 12 12)">' +
                        '<path d="M12 22 C12 22, 3 15.6, 3 9.4 C3 6.2, 5.4 3.8, 8.3 3.8 C10.1 3.8, 11.4 4.8, 12 6.1 C12.6 4.8, 13.9 3.8, 15.7 3.8 C18.6 3.8, 21 6.2, 21 9.4 C21 15.6, 12 22, 12 22 Z" fill="#f43f5e"/>' +
                    '</g>' +
                    '<g transform="translate(13 8) rotate(14 10 10) scale(0.75)">' +
                        '<path d="M12 22 C12 22, 3 15.6, 3 9.4 C3 6.2, 5.4 3.8, 8.3 3.8 C10.1 3.8, 11.4 4.8, 12 6.1 C12.6 4.8, 13.9 3.8, 15.7 3.8 C18.6 3.8, 21 6.2, 21 9.4 C21 15.6, 12 22, 12 22 Z" fill="#fda4af"/>' +
                    '</g>' +
                '</svg>' +
            '</div>' +
            '<div class="seasonal-val-rim"></div>' +
            '<div class="seasonal-val-sky">' + hearts + '</div>'
        );
    }

    function springMarkup() {
        const petals = [
            { x: '12%', sz: '8px', dur: '5.1s', del: '-0.6s', dx: '-18px', c: '#fbcfe8' },
            { x: '26%', sz: '7px', dur: '5.8s', del: '-2.3s', dx: '-24px', c: '#f9a8d4' },
            { x: '43%', sz: '9px', dur: '4.9s', del: '-1.1s', dx: '-20px', c: '#fce7f3' },
            { x: '59%', sz: '7px', dur: '5.5s', del: '-3.4s', dx: '-16px', c: '#f9a8d4' },
            { x: '76%', sz: '8px', dur: '5.2s', del: '-1.8s', dx: '-22px', c: '#fbcfe8' },
            { x: '91%', sz: '7px', dur: '4.8s', del: '-0.3s', dx: '-18px', c: '#fce7f3' },
        ]
            .map(
                (p) =>
                    '<div class="seasonal-petal" style="--x:' + p.x + ';--sz:' + p.sz + ';--dur:' + p.dur + ';--del:' + p.del + ';--dx:' + p.dx + '">' +
                        '<svg viewBox="0 0 12 12" fill="none"><path d="M6 1 C9 3, 10 8, 6 11 C2 8, 3 3, 6 1 Z" fill="' + p.c + '"/></svg>' +
                    '</div>'
            )
            .join('');
        return (
            '<div class="seasonal-inner-clip"><div class="seasonal-spr-mist"></div></div>' +
            '<div class="seasonal-spr-corner">' +
                '<svg viewBox="0 0 40 32" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                    '<path d="M22 18 C28 14, 34 15, 36 19 C32 21, 26 21, 22 18 Z" fill="#4ade80"/>' +
                    '<path d="M12 20 C6 19, 3 22, 4 26 C8 26, 12 24, 12 20 Z" fill="#22c55e"/>' +
                    '<g fill="#f9a8d4">' +
                        '<circle cx="17" cy="9" r="4.4"/><circle cx="23" cy="13" r="4.4"/><circle cx="20.8" cy="19.5" r="4.4"/>' +
                        '<circle cx="13.2" cy="19.5" r="4.4"/><circle cx="11" cy="13" r="4.4"/>' +
                    '</g>' +
                    '<circle cx="17" cy="15" r="3.1" fill="#fde047"/>' +
                '</svg>' +
            '</div>' +
            '<div class="seasonal-spr-rim"></div>' +
            '<div class="seasonal-spr-sky">' + petals + '</div>'
        );
    }

    function heritageMarkup() {
        const embers = [
            { x: '10%', sz: '3px', dur: '3.2s', del: '-0.4s', dx: '8px', c: '#fb923c' },
            { x: '22%', sz: '2.5px', dur: '3.8s', del: '-1.7s', dx: '-6px', c: '#fde047' },
            { x: '37%', sz: '3.2px', dur: '3.4s', del: '-2.5s', dx: '10px', c: '#f97316' },
            { x: '54%', sz: '2.4px', dur: '4.0s', del: '-0.9s', dx: '-8px', c: '#fde047' },
            { x: '68%', sz: '3px', dur: '3.5s', del: '-1.9s', dx: '7px', c: '#ef4444' },
            { x: '82%', sz: '2.6px', dur: '3.7s', del: '-0.6s', dx: '-6px', c: '#fb923c' },
            { x: '93%', sz: '3px', dur: '3.1s', del: '-2.2s', dx: '6px', c: '#fde047' },
        ]
            .map(
                (e) =>
                    '<span class="seasonal-ember" style="--x:' + e.x + ';--sz:' + e.sz + ';--dur:' + e.dur + ';--del:' + e.del + ';--dx:' + e.dx + ';--c:' + e.c + '"></span>'
            )
            .join('');
        return (
            '<div class="seasonal-inner-clip"><div class="seasonal-her-mist"></div></div>' +
            '<div class="seasonal-her-corner">' +
                '<svg viewBox="0 0 38 32" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                    '<path d="M18 4 C23 10, 26 14.5, 25 20.5 C24.2 25, 21.2 27.5, 17.5 27.5 C13.2 27.5, 10 24.5, 10 19.5 C10 15.2, 13.4 11.2, 18 4 Z" fill="#f97316"/>' +
                    '<path d="M18 11 C21 15, 22.5 18, 21.8 21.5 C21.2 24.2, 19.6 25.6, 17.5 25.6 C15.2 25.6, 13.4 23.8, 13.4 21 C13.4 18.2, 15.4 15.2, 18 11 Z" fill="#fde047"/>' +
                    '<path d="M7 26.5 H29" stroke="#22c55e" stroke-width="2.2" stroke-linecap="round"/>' +
                '</svg>' +
            '</div>' +
            '<div class="seasonal-her-rim"></div>' +
            '<div class="seasonal-her-sky">' + embers + '</div>'
        );
    }

    function markupForSeason(season, uid) {
        if (season === 'christmas') return christmasMarkup(uid);
        if (season === 'easter') return easterMarkup();
        if (season === 'new_year') return newYearMarkup();
        if (season === 'halloween') return halloweenMarkup(uid);
        if (season === 'valentine') return valentineMarkup();
        if (season === 'spring') return springMarkup();
        if (season === 'heritage') return heritageMarkup();
        return '';
    }

    function applySeason(season, mode) {
        const active = VALID_SEASONS.has(season) ? season : 'none';
        const hosts = document.querySelectorAll(TARGET_SELECTORS.join(', '));
        hosts.forEach((host) => {
            const existing = host.querySelector(':scope > .seasonal-composer-decor');
            if (host.id === 'studio-composer' && (!mode || mode === 'auto')) {
                existing?.remove();
                host.classList.remove('seasonal-composer-host');
                return;
            }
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
            layer.innerHTML = markupForSeason(active, uid);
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
        applySeason(resolveSeason(cachedMode), cachedMode);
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
            applySeason(resolveSeason(mode), mode);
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
        VALID_SEASONS: Array.from(VALID_SEASONS),
    };
})();
