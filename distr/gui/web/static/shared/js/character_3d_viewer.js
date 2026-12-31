import * as THREE from '../../vendor/three/three.module.min.js';
import { GLTFLoader } from '../../vendor/three/GLTFLoader.js';

/**
 * All 14 Hayley event-hook skeletal poses (local Euler XYZ delta offsets in radians
 * applied on top of each bone's rest quaternion from character.glb).
 */
const HOOK_POSES = {
    idle: {
        Spine1: [0, 0, 0], Neck: [0, 0, 0], Head: [-0.02, 0, 0],
        LeftArm: [0.36, 0, 0.06], RightArm: [0.36, 0, -0.06],
        LeftForeArm: [0.12, 0, 0.18], RightForeArm: [0.12, 0, -0.18]
    },
    hands_free_listening: {
        Spine1: [0.06, 0.05, 0], Neck: [0.03, -0.06, 0.05], Head: [0.02, -0.08, 0.10],
        LeftArm: [0.34, 0, 0.08], RightArm: [-0.55, 0.10, -0.65],
        LeftForeArm: [0.15, 0, 0.22], RightForeArm: [0.85, 0, -1.55]
    },
    ptt_active: {
        Spine1: [0.08, 0, 0], Neck: [0.04, 0, 0], Head: [0.02, 0, 0.04],
        LeftArm: [0.12, 0, 0.42], RightArm: [0.12, 0, -0.42],
        LeftForeArm: [0.45, 0, 1.05], RightForeArm: [0.45, 0, -1.05]
    },
    dictation: {
        Spine1: [0.05, 0.04, 0], Neck: [0.07, 0.04, -0.03], Head: [0.08, 0.04, -0.03],
        LeftArm: [0.15, 0, 0.50], RightArm: [0.10, 0, -0.58],
        LeftForeArm: [0.65, 0, 1.15], RightForeArm: [0.75, 0, -1.25]
    },
    ticket_dictation: {
        Spine1: [0.05, -0.04, 0], Neck: [0.05, -0.03, 0.02], Head: [0.05, -0.04, 0.03],
        LeftArm: [0.12, 0, 0.52], RightArm: [0.08, 0, -0.52],
        LeftForeArm: [0.70, 0, 1.20], RightForeArm: [0.65, 0, -1.18]
    },
    recording_action: {
        Spine1: [0.04, 0, 0], Neck: [0.02, 0, 0], Head: [0, 0, 0],
        LeftArm: [-0.15, 0, 0.52], RightArm: [-0.15, 0, -0.52],
        LeftForeArm: [0.65, 0, 1.35], RightForeArm: [0.65, 0, -1.35]
    },
    file_drop_success: {
        Spine1: [-0.04, 0, 0], Neck: [-0.03, 0, 0], Head: [-0.05, 0.04, -0.05],
        LeftArm: [-0.55, 0, 0.35], RightArm: [-0.55, 0, -0.35],
        LeftForeArm: [0.25, 0, 1.25], RightForeArm: [0.25, 0, -1.25]
    },
    tts_response: {
        Spine1: [0.03, 0, 0], Neck: [0.01, 0, 0], Head: [-0.01, 0, 0.02],
        LeftArm: [0.18, 0, 0.38], RightArm: [0.14, 0, -0.42],
        LeftForeArm: [0.42, 0, 0.92], RightForeArm: [0.45, 0, -0.98]
    },
    talking: {
        Spine1: [0.04, 0.02, 0], Neck: [0.01, -0.02, 0.02], Head: [-0.01, 0.02, 0.03],
        LeftArm: [0.10, 0, 0.45], RightArm: [0.06, 0, -0.48],
        LeftForeArm: [0.48, 0, 1.05], RightForeArm: [0.50, 0, -1.12]
    },
    running_action: {
        Spine1: [0.07, 0, 0], Neck: [0.05, 0, 0], Head: [0.04, 0, 0],
        LeftArm: [0.12, 0, 0.55], RightArm: [0.12, 0, -0.55],
        LeftForeArm: [0.65, 0, 1.18], RightForeArm: [0.65, 0, -1.18]
    },
    running_step_runner: {
        Spine1: [0.05, 0, 0], Neck: [0.03, 0, 0], Head: [0.02, 0, 0.02],
        LeftArm: [0.05, 0, 0.45], RightArm: [0.05, 0, -0.45],
        LeftForeArm: [0.45, 0, 1.10], RightForeArm: [0.45, 0, -1.10]
    },
    snippet_copied: {
        Spine1: [-0.02, -0.04, 0], Neck: [-0.02, 0.03, -0.04], Head: [-0.04, 0.06, -0.07],
        LeftArm: [0.34, 0, 0.08], RightArm: [-0.35, 0, -0.52],
        LeftForeArm: [0.14, 0, 0.20], RightForeArm: [0.50, 0, -1.30]
    },
    thinking: {
        Spine1: [0.02, -0.05, 0], Neck: [-0.03, 0.08, -0.05], Head: [-0.08, 0.12, -0.09],
        LeftArm: [0.28, 0, 0.42], RightArm: [-0.35, 0.05, -0.68],
        LeftForeArm: [0.70, 0, 0.85], RightForeArm: [0.95, 0, -1.62]
    },
    needs_attention: {
        Spine1: [0.06, 0, 0], Neck: [-0.02, 0, 0.04], Head: [-0.04, 0, 0.06],
        LeftArm: [0.32, 0, 0.08], RightArm: [-0.58, 0, -0.58],
        LeftForeArm: [0.14, 0, 0.20], RightForeArm: [0.55, 0, -1.45]
    }
};

const POSE_BONES = ['Spine1', 'Neck', 'Head', 'LeftArm', 'RightArm', 'LeftForeArm', 'RightForeArm'];

/**
 * Real-time transparent 3D character viewer (Three.js + GLB skeleton + ARKit/Oculus morph targets).
 * Supports all 14 Hayley event-hook skeletal poses, realistic co-articulated speech, and blinking.
 */
export function mountCharacter3D(container, options = {}) {
    const modelUrl = options.modelUrl || '/api/skins/3d-character/preview/character.glb';
    const compact = Boolean(options.compact);
    const framing = options.framing || 'bust'; // 'bust' | 'closeup'
    const interactive = Boolean(options.interactive);

    const canvas = document.createElement('canvas');
    canvas.dataset.character3d = 'true';
    canvas.style.cssText = 'width:100%; height:100%; display:block; background:transparent;';
    container.innerHTML = '';
    container.appendChild(canvas);

    const renderer = new THREE.WebGLRenderer({
        canvas,
        alpha: true,
        antialias: true,
        powerPreference: 'high-performance',
        preserveDrawingBuffer: true
    });
    renderer.setClearColor(0x000000, 0);
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, compact ? 1.5 : 2));
    renderer.outputColorSpace = THREE.SRGBColorSpace;
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 1.08;

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(26, 1, 0.05, 50);

    const hemi = new THREE.HemisphereLight(0xf8fafc, 0x334155, 1.35);
    scene.add(hemi);
    const keyLight = new THREE.DirectionalLight(0xfff7ed, 1.65);
    keyLight.position.set(1.2, 2.2, 2.4);
    scene.add(keyLight);
    const rimLight = new THREE.DirectionalLight(0x93c5fd, 0.85);
    rimLight.position.set(-1.6, 1.6, -1.8);
    scene.add(rimLight);
    const fillLight = new THREE.DirectionalLight(0xe2e8f0, 0.55);
    fillLight.position.set(-1.2, 0.8, 1.8);
    scene.add(fillLight);

    const rootGroup = new THREE.Group();
    scene.add(rootGroup);

    let headY = 1.56;
    let morphMeshes = [];
    let bones = {};
    let restQuats = {};
    const boneAngles = {};
    POSE_BONES.forEach((b) => { boneAngles[b] = HOOK_POSES.idle[b].slice(); });

    let currentFraming = framing;
    let disposed = false;
    let rafId = null;
    let speaking = Boolean(options.speaking);
    let hookState = 'idle';

    // Live audio levels
    let targetRms = 0, targetBass = 0, targetMid = 0, targetTreble = 0;
    let smoothRms = 0, smoothBass = 0, smoothMid = 0, smoothTreble = 0;
    let lastAudioTs = 0;
    const smoothMorphs = {};

    // Blinking state
    let blinkValue = 0;
    let blinkPhase = 0;
    let nextBlinkIn = 1.8 + Math.random() * 2.2;

    // Subtle pointer look-at
    let lookX = 0;
    let lookY = 0;
    if (interactive) {
        canvas.addEventListener('pointermove', (e) => {
            const rect = canvas.getBoundingClientRect();
            if (!rect.width || !rect.height) return;
            lookX = Math.max(-1, Math.min(1, ((e.clientX - rect.left) / rect.width) * 2 - 1));
            lookY = Math.max(-1, Math.min(1, ((e.clientY - rect.top) / rect.height) * 2 - 1));
        });
        canvas.addEventListener('pointerleave', () => {
            lookX = 0;
            lookY = 0;
        });
    }

    function applyCameraFraming() {
        const w = Math.max(1, container.clientWidth || options.size || 220);
        const h = Math.max(1, container.clientHeight || options.size || 220);
        renderer.setSize(w, h, false);
        camera.aspect = w / h;
        if (currentFraming === 'closeup') {
            camera.fov = 22;
            camera.position.set(0, headY - 0.005, 0.78);
            camera.lookAt(0, headY - 0.015, 0);
        } else {
            camera.fov = 26;
            camera.position.set(0, headY - 0.06, 1.18);
            camera.lookAt(0, headY - 0.09, 0);
        }
        camera.updateProjectionMatrix();
    }

    const _tmpEuler = new THREE.Euler(0, 0, 0, 'XYZ');
    const _tmpQuat = new THREE.Quaternion();

    function applyBonePose(name, rx, ry, rz) {
        const bone = bones[name];
        const rest = restQuats[name];
        if (!bone || !rest) return;
        _tmpEuler.set(rx, ry, rz, 'XYZ');
        _tmpQuat.setFromEuler(_tmpEuler);
        bone.quaternion.copy(rest).multiply(_tmpQuat);
    }

    function setMorphSmooth(name, target, blend) {
        const prev = smoothMorphs[name] || 0;
        const next = prev + (Math.max(0, Math.min(1, target)) - prev) * blend;
        smoothMorphs[name] = next;
        for (let i = 0; i < morphMeshes.length; i++) {
            const mesh = morphMeshes[i];
            const idx = mesh.morphTargetDictionary?.[name];
            if (idx !== undefined && mesh.morphTargetInfluences) {
                mesh.morphTargetInfluences[idx] = next;
            }
        }
    }

    const loader = new GLTFLoader();
    loader.load(
        modelUrl,
        (gltf) => {
            if (disposed) return;
            const model = gltf.scene;
            rootGroup.add(model);

            model.traverse((obj) => {
                if (obj.isMesh && obj.morphTargetDictionary && obj.morphTargetInfluences) {
                    morphMeshes.push(obj);
                }
                if (obj.isBone && obj.name) {
                    bones[obj.name] = obj;
                    restQuats[obj.name] = obj.quaternion.clone();
                }
                if (obj.isMesh) {
                    obj.frustumCulled = false;
                }
            });

            POSE_BONES.forEach((b) => {
                const a = boneAngles[b];
                applyBonePose(b, a[0], a[1], a[2]);
            });
            model.updateMatrixWorld(true);

            if (bones.Head) {
                const headPos = new THREE.Vector3();
                bones.Head.getWorldPosition(headPos);
                headY = headPos.y + 0.04;
            } else {
                const box = new THREE.Box3().setFromObject(model);
                headY = box.max.y - (box.max.y - box.min.y) * 0.12;
            }

            applyCameraFraming();
            renderer.render(scene, camera);
            canvas.dataset.modelLoaded = 'true';
        },
        undefined,
        (err) => {
            console.error('Character3D: failed to load GLB:', err);
            canvas.dataset.modelError = String(err?.message || err);
        }
    );

    const resizeObserver = typeof ResizeObserver !== 'undefined'
        ? new ResizeObserver(() => { if (!disposed) applyCameraFraming(); })
        : null;
    if (resizeObserver) resizeObserver.observe(container);
    applyCameraFraming();

    let lastTs = performance.now();
    let elapsed = 0;

    function tick(ts) {
        if (disposed) return;
        rafId = requestAnimationFrame(tick);
        if (!canvas.isConnected) {
            lastTs = ts;
            return;
        }
        const rawDt = (ts - lastTs) / 1000;
        if (compact && rawDt < 0.032) return;
        lastTs = ts;
        const dt = Math.max(0.008, Math.min(0.08, rawDt));
        elapsed += dt;

        // Natural non-periodic eye blinking
        if (blinkPhase > 0) {
            blinkPhase += dt * 7.2;
            if (blinkPhase >= 2.0) {
                blinkPhase = 0;
                blinkValue = 0;
                nextBlinkIn = 2.4 + Math.random() * 3.4;
            } else {
                blinkValue = blinkPhase <= 1.0 ? blinkPhase : (2.0 - blinkPhase);
            }
        } else {
            nextBlinkIn -= dt;
            if (nextBlinkIn <= 0) blinkPhase = 0.01;
        }

        // Speech energy
        let rms = 0, bass = 0, mid = 0, treble = 0;
        const audioFresh = (ts - lastAudioTs) < 280;
        if (audioFresh) {
            rms = targetRms; bass = targetBass; mid = targetMid; treble = targetTreble;
        } else if (speaking || hookState === 'talking' || hookState === 'tts_response') {
            const syl = Math.max(0, Math.sin(elapsed * 11.5) * 0.55 + Math.sin(elapsed * 6.3 + 1.1) * 0.45);
            const phrase = 0.55 + 0.45 * Math.sin(elapsed * 2.4);
            rms = Math.min(1, syl * phrase * 1.10);
            bass = rms * (0.65 + 0.35 * Math.abs(Math.sin(elapsed * 4.1)));
            mid = rms * (0.7 + 0.3 * Math.abs(Math.cos(elapsed * 7.3)));
            treble = rms * (0.45 + 0.55 * Math.abs(Math.sin(elapsed * 13.7)));
        }

        const atk = Math.min(1, dt * 24);
        const rel = Math.min(1, dt * 13);
        smoothRms += (rms - smoothRms) * (rms > smoothRms ? atk : rel);
        smoothBass += (bass - smoothBass) * (bass > smoothBass ? atk : rel);
        smoothMid += (mid - smoothMid) * (mid > smoothMid ? atk : rel);
        smoothTreble += (treble - smoothTreble) * (treble > smoothTreble ? atk : rel);

        // Co-articulated ARKit + Oculus speech visemes + hook facial expressions
        const mTargets = {
            eyeBlinkLeft: blinkValue,
            eyeBlinkRight: blinkValue,
            mouthSmileLeft: 0.10,
            mouthSmileRight: 0.10,
            cheekSquintLeft: 0, cheekSquintRight: 0,
            eyeWideLeft: 0, eyeWideRight: 0,
            eyeLookUpLeft: 0, eyeLookUpRight: 0,
            eyeLookDownLeft: 0, eyeLookDownRight: 0,
            eyeLookInLeft: 0, eyeLookOutRight: 0,
            browInnerUp: 0, browOuterUpLeft: 0, browOuterUpRight: 0,
            browDownLeft: 0, browDownRight: 0,
            mouthPressLeft: 0, mouthPressRight: 0,
            jawOpen: 0, mouthOpen: 0, viseme_aa: 0, viseme_O: 0,
            viseme_E: 0, viseme_FF: 0, viseme_SS: 0,
            mouthFunnel: 0, mouthPucker: 0, mouthStretchLeft: 0, mouthStretchRight: 0
        };

        if (hookState === 'hands_free_listening') {
            mTargets.browInnerUp = 0.25; mTargets.eyeWideLeft = 0.18; mTargets.eyeWideRight = 0.18;
            mTargets.mouthSmileLeft = 0.18; mTargets.mouthSmileRight = 0.18;
        } else if (hookState === 'ptt_active') {
            mTargets.browOuterUpLeft = 0.22; mTargets.browOuterUpRight = 0.22;
            mTargets.eyeWideLeft = 0.15; mTargets.eyeWideRight = 0.15;
        } else if (hookState === 'dictation' || hookState === 'ticket_dictation') {
            mTargets.eyeLookDownLeft = 0.35; mTargets.eyeLookDownRight = 0.35;
            mTargets.browDownLeft = 0.12; mTargets.browDownRight = 0.12;
        } else if (hookState === 'recording_action') {
            mTargets.eyeWideLeft = 0.22; mTargets.eyeWideRight = 0.22;
        } else if (hookState === 'file_drop_success') {
            mTargets.mouthSmileLeft = 0.65; mTargets.mouthSmileRight = 0.65;
            mTargets.cheekSquintLeft = 0.45; mTargets.cheekSquintRight = 0.45;
            mTargets.browOuterUpLeft = 0.25; mTargets.browOuterUpRight = 0.25;
        } else if (hookState === 'snippet_copied') {
            mTargets.mouthSmileLeft = 0.48; mTargets.mouthSmileRight = 0.48;
            mTargets.eyeBlinkRight = Math.max(blinkValue, Math.sin(elapsed * 2.2) > 0.35 ? 0.85 : 0);
        } else if (hookState === 'thinking') {
            mTargets.eyeLookUpLeft = 0.45; mTargets.eyeLookUpRight = 0.45;
            mTargets.eyeLookInLeft = 0.30; mTargets.eyeLookOutRight = 0.30;
            mTargets.browInnerUp = 0.28; mTargets.browOuterUpLeft = 0.35;
            mTargets.mouthSmileLeft = 0.04; mTargets.mouthSmileRight = 0.04;
            mTargets.mouthPressLeft = 0.22; mTargets.mouthPressRight = 0.22;
        } else if (hookState === 'needs_attention') {
            mTargets.eyeWideLeft = 0.42; mTargets.eyeWideRight = 0.42;
            mTargets.browInnerUp = 0.45; mTargets.browOuterUpLeft = 0.40; mTargets.browOuterUpRight = 0.40;
            mTargets.mouthSmileLeft = 0.28; mTargets.mouthSmileRight = 0.28;
        } else if (hookState === 'running_action' || hookState === 'running_step_runner') {
            mTargets.browDownLeft = 0.16; mTargets.browDownRight = 0.16;
            mTargets.mouthSmileLeft = 0.14; mTargets.mouthSmileRight = 0.14;
        }

        if (smoothRms > 0.04) {
            const sylGate = 0.68 + 0.32 * Math.sin(elapsed * 16.0);
            const jaw = Math.min(0.46, smoothRms * 0.56 * sylGate);
            const oo = Math.min(0.45, Math.max(0, smoothBass * 0.62 - smoothMid * 0.20));
            const ee = Math.min(0.45, Math.max(0, smoothMid * 0.65 - smoothBass * 0.25));
            const ff = Math.min(0.45, Math.max(0, smoothTreble * 0.72 - smoothBass * 0.30));
            const aa = Math.min(0.36, Math.max(0, smoothRms * 0.42 - oo * 0.35 - ff * 0.35));
            mTargets.jawOpen = jaw;
            mTargets.mouthOpen = jaw * 0.15;
            mTargets.viseme_aa = aa;
            mTargets.viseme_O = oo;
            mTargets.viseme_E = ee;
            mTargets.viseme_FF = ff;
            mTargets.viseme_SS = ff * 0.50;
            mTargets.mouthFunnel = oo * 0.50;
            mTargets.mouthPucker = oo * 0.22;
            mTargets.mouthStretchLeft = ee * 0.42;
            mTargets.mouthStretchRight = ee * 0.42;
            mTargets.browInnerUp = Math.max(mTargets.browInnerUp, Math.min(0.30, smoothRms * 0.30));
            mTargets.mouthSmileLeft = Math.max(mTargets.mouthSmileLeft, 0.12 + smoothRms * 0.14);
            mTargets.mouthSmileRight = Math.max(mTargets.mouthSmileRight, 0.12 + smoothRms * 0.14);
        }

        const mBlend = Math.min(1, dt * 18);
        Object.keys(mTargets).forEach((k) => setMorphSmooth(k, mTargets[k], mBlend));

        // Smooth skeletal pose interpolation + live hook motion
        const base = HOOK_POSES[hookState] || HOOK_POSES.idle;
        const pBlend = Math.min(1, dt * 8.5);
        const dyn = {
            Spine1: [Math.sin(elapsed * 1.55) * 0.015, Math.sin(elapsed * 0.65) * 0.02, 0],
            Neck: [Math.sin(elapsed * 0.95) * 0.02 + lookY * 0.08, Math.sin(elapsed * 0.6) * 0.04 + lookX * 0.14, 0],
            Head: [Math.cos(elapsed * 0.85) * 0.025 + lookY * 0.10, Math.sin(elapsed * 0.52 + 0.7) * 0.05 + lookX * 0.18, Math.sin(elapsed * 0.45) * 0.025],
            LeftArm: [0, 0, 0], RightArm: [0, 0, 0], LeftForeArm: [0, 0, 0], RightForeArm: [0, 0, 0]
        };

        if (speaking || hookState === 'talking' || hookState === 'tts_response') {
            const talkE = Math.max(0, smoothRms);
            const gest = talkE * 0.22 * Math.sin(elapsed * 4.2);
            dyn.Head[0] += talkE * 0.09 * Math.sin(elapsed * 6.5);
            dyn.LeftForeArm[2] += gest;
            dyn.RightForeArm[2] -= gest * 1.15;
        } else if (hookState === 'dictation' || hookState === 'ticket_dictation') {
            dyn.RightForeArm[2] += Math.sin(elapsed * 9.0) * 0.08;
        } else if (hookState === 'running_action') {
            const w = Math.sin(elapsed * 10.5) * 0.10;
            dyn.LeftForeArm[2] += w; dyn.RightForeArm[2] -= w;
        } else if (hookState === 'running_step_runner') {
            const b = Math.sin(elapsed * 5.2) * 0.14;
            dyn.LeftForeArm[2] += b; dyn.RightForeArm[2] += b;
        } else if (hookState === 'needs_attention') {
            dyn.RightForeArm[2] += Math.sin(elapsed * 9.5) * 0.34;
        } else if (hookState === 'file_drop_success') {
            const c = Math.sin(elapsed * 5.0) * 0.10;
            dyn.LeftForeArm[2] += c; dyn.RightForeArm[2] -= c;
        }

        POSE_BONES.forEach((b) => {
            const tgt = base[b] || HOOK_POSES.idle[b];
            const d = dyn[b];
            const cur = boneAngles[b];
            for (let k = 0; k < 3; k++) {
                cur[k] += ((tgt[k] + d[k]) - cur[k]) * pBlend;
            }
            applyBonePose(b, cur[0], cur[1], cur[2]);
        });

        renderer.render(scene, camera);
    }

    rafId = requestAnimationFrame(tick);

    return {
        canvas,
        setSpeaking(next) {
            speaking = Boolean(next);
            if (speaking && hookState === 'idle') hookState = 'talking';
            if (!speaking && hookState === 'talking') hookState = 'idle';
        },
        isSpeaking() {
            return speaking;
        },
        triggerBlink() {
            blinkPhase = 0.01;
        },
        setFraming(next) {
            currentFraming = next === 'closeup' ? 'closeup' : 'bust';
            applyCameraFraming();
        },
        setHookState(hook) {
            const norm = String(hook || 'idle').toLowerCase();
            hookState = HOOK_POSES[norm] ? norm : 'idle';
            if (hookState === 'idle') {
                targetRms = targetBass = targetMid = targetTreble = 0;
            }
        },
        pushAudio(rms, bass, mid, treble) {
            targetRms = Math.max(0, Math.min(1, Number(rms) || 0));
            targetBass = Math.max(0, Math.min(1, Number(bass) || targetRms * 0.9));
            targetMid = Math.max(0, Math.min(1, Number(mid) || targetRms));
            targetTreble = Math.max(0, Math.min(1, Number(treble) || targetRms * 0.75));
            lastAudioTs = performance.now();
        },
        resetAudio() {
            targetRms = targetBass = targetMid = targetTreble = 0;
            lastAudioTs = 0;
        },
        dispose() {
            disposed = true;
            if (rafId !== null) cancelAnimationFrame(rafId);
            if (resizeObserver) resizeObserver.disconnect();
            renderer.dispose();
        }
    };
}

window.DecisionsCharacter3D = { mount: mountCharacter3D };
