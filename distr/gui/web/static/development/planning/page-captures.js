// Storefront page cards only. A missing set keeps the stencil for every other project.
// notFound marks a saved capture of the site's own not-found screen. Those stay in their access group, but not as the large cards.
export const pageCaptureSets = [
  {
    "workspaceId": 4,
    "projectId": 2,
    "rootPrefix": "/Users/demo/development/WORK/EXAMPLE-STUDIO/www.storefront.example.com",
    "baseUrl": "https://www.storefront.example.com",
    "pages": {
      "page-register": {
        "image": "/static/development/planning/captures/storefront/page-register.png"
      },
      "page-activate": {
        "image": null,
        "reason": "left the page URL; ended on https://www.storefront.example.com/activate/failed"
      },
      "page-resend-activation": {
        "image": "/static/development/planning/captures/storefront/page-resend-activation.png",
        "notFound": true
      },
      "page-profile": {
        "image": "/static/development/planning/captures/storefront/page-profile.png",
        "notFound": true
      },
      "page-profile-lookup": {
        "image": "/static/development/planning/captures/storefront/page-profile-lookup.png",
        "notFound": true
      },
      "page-reset-password": {
        "image": "/static/development/planning/captures/storefront/page-reset-password.png"
      },
      "page-forgot-password": {
        "image": "/static/development/planning/captures/storefront/page-forgot-password.png"
      },
      "page-change-password": {
        "image": "/static/development/planning/captures/storefront/page-change-password.png",
        "notFound": true
      },
      "page-change-email": {
        "image": "/static/development/planning/captures/storefront/page-change-email.png",
        "notFound": true
      },
      "page-confirm-email": {
        "image": "/static/development/planning/captures/storefront/page-confirm-email.png",
        "notFound": true
      },
      "page-valuecard-register": {
        "image": "/static/development/planning/captures/storefront/page-valuecard-register.png",
        "notFound": true
      },
      "page-submit-temporary-perk-card": {
        "image": "/static/development/planning/captures/storefront/page-submit-temporary-perk-card.png",
        "notFound": true
      },
      "page-perk-card-lookup": {
        "image": "/static/development/planning/captures/storefront/page-perk-card-lookup.png",
        "notFound": true
      },
      "page-perk-card-receiver": {
        "image": "/static/development/planning/captures/storefront/page-perk-card-receiver.png",
        "notFound": true
      },
      "page-session": {
        "image": "/static/development/planning/captures/storefront/page-session.png",
        "notFound": true
      },
      "page-logout": {
        "image": null,
        "reason": "redirected to login (https://www.storefront.example.com/login)"
      },
      "page-validate-reset-link": {
        "image": "/static/development/planning/captures/storefront/page-validate-reset-link.png",
        "notFound": true
      },
      "page-validate-password": {
        "image": "/static/development/planning/captures/storefront/page-validate-password.png",
        "notFound": true
      },
      "page-confirm-reset-password": {
        "image": "/static/development/planning/captures/storefront/page-confirm-reset-password.png",
        "notFound": true
      },
      "page-provinces": {
        "image": "/static/development/planning/captures/storefront/page-provinces.png",
        "notFound": true
      },
      "page-cities": {
        "image": "/static/development/planning/captures/storefront/page-cities.png",
        "notFound": true
      },
      "page-suburbs": {
        "image": "/static/development/planning/captures/storefront/page-suburbs.png",
        "notFound": true
      },
      "page-location-search": {
        "image": "/static/development/planning/captures/storefront/page-location-search.png",
        "notFound": true
      },
      "page-catalogue-upload": {
        "image": "/static/development/planning/captures/storefront/page-catalogue-upload.png",
        "notFound": true
      },
      "page-upload-files": {
        "image": "/static/development/planning/captures/storefront/page-upload-files.png",
        "notFound": true
      },
      "page-delete-files": {
        "image": "/static/development/planning/captures/storefront/page-delete-files.png",
        "notFound": true
      },
      "page-analyze-files": {
        "image": "/static/development/planning/captures/storefront/page-analyze-files.png",
        "notFound": true
      },
      "page-catalogue-preflight": {
        "image": "/static/development/planning/captures/storefront/page-catalogue-preflight.png"
      },
      "page-list": {
        "image": "/static/development/planning/captures/storefront/page-list.png",
        "notFound": true
      },
      "page-detail": {
        "image": null,
        "reason": "no concrete GET url (empty route or path parameter)"
      },
      "page-admin-send-again": {
        "image": null,
        "reason": "no concrete GET url (empty route or path parameter)"
      },
      "page-login-required": {
        "image": null,
        "reason": "no concrete GET url (empty route or path parameter)"
      },
      "page-login-required-2": {
        "image": null,
        "reason": "no concrete GET url (empty route or path parameter)"
      },
      "page-email-send-test": {
        "image": null,
        "reason": "no concrete GET url (empty route or path parameter)"
      },
      "page-home": {
        "image": "/static/development/planning/captures/storefront/page-home.png"
      },
      "page-robots-txt": {
        "image": "/static/development/planning/captures/storefront/page-robots-txt.png"
      },
      "page-versioned-cache-sitemap": {
        "image": "/static/development/planning/captures/storefront/page-versioned-cache-sitemap.png"
      },
      "page-versioned-cache-sitemap-2": {
        "image": null,
        "reason": "no concrete GET url (empty route or path parameter)"
      },
      "page-serve-nocache-media": {
        "image": null,
        "reason": "no concrete GET url (empty route or path parameter)"
      },
      "missing-admin-index": {
        "image": null,
        "reason": "no concrete GET url (empty route or path parameter)"
      },
      "missing-admin-commands": {
        "image": null,
        "reason": "redirected to login (https://www.storefront.example.com/admin/login/?next=/admin/commands)"
      }
    }
  }
];

function liveShotSet(workspace) {
    const shots = workspace?.interface_shots;
    if (!shots || typeof shots !== 'object') return { pages: {}, byRoute: {} };
    const pages = {};
    const byRoute = {};
    const norm = (route) => {
        const path = String(route || '').split(/[?#]/)[0].replace(/\/+$/, '') || '/';
        return path.startsWith('/') ? path : `/${path}`;
    };
    for (const [name, meta] of Object.entries(shots)) {
        if (!meta || !(meta.image || meta.thumb)) continue;
        const shot = {
            image: meta.thumb || (meta.image ? `${meta.image}?thumb=1` : ''),
            full: meta.image || '',
            captured_at: meta.captured_at || '',
            current: meta.current !== false,
            name,
            route: norm(meta.route || meta.url || ''),
        };
        pages[name] = shot;
        if (shot.route) byRoute[shot.route] = shot;
    }
    return { pages, byRoute };
}

export function pageCaptureFor(workspace) {
    const root = String(workspace?.root_path || '').replace(/\/+$/, '');
    const workspaceId = Number(workspace?.id);
    const projectId = Number(workspace?.project_id);
    const bundled = pageCaptureSets.find((set) => {
        if (root === set.rootPrefix || root.startsWith(set.rootPrefix + '/')) return true;
        if (workspaceId === set.workspaceId) return true;
        return projectId === set.projectId && root.includes('storefront');
    }) || null;
    const live = liveShotSet(workspace);
    if (!Object.keys(live.pages).length) return bundled;
    // Live captures in planning/ win over the frozen static set.
    return {
        ...(bundled || {}),
        pages: { ...(bundled?.pages || {}), ...live.pages },
        byRoute: { ...(bundled?.byRoute || {}), ...live.byRoute },
    };
}
