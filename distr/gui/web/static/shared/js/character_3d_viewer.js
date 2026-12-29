import * as THREE from '../../vendor/three/three.module.min.js';
import { GLTFLoader } from '../../vendor/three/GLTFLoader.js';

/**
 * Real-time transparent 3D character viewer (Three.js + GLB skeleton + ARKit/Oculus morph targets).
 * Hyper-focused on expressive 3D mouth movement (jawOpen + visemes) and natural eye blinking.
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

    // Soft 3-point studio lighting so the 3D mesh reads clearly on any desktop background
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
    let currentFraming = framing;
    let disposed = false;
    let rafId = null;
    let speaking = Boolean(options.speaking);
    let hookState = 'idle';

    // Live audio levels (from desktop push_tts_levels or preview speech)
    let targetRms = 0;
    let targetBass = 0;
    let targetMid = 0;
    let targetTreble = 0;
    let smoothRms = 0;
    let smoothBass = 0;
    let smoothMid = 0;
    let smoothTreble = 0;
    let lastAudioTs = 0;

    // Blinking state
    let blinkValue = 0;
    let blinkPhase = 0; // 0 = open, >0 = closing/opening progress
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
            camera.fov = 25;
            camera.position.set(0, headY - 0.04, 1.08);
            camera.lookAt(0, headY - 0.06, 0);
        }
        camera.updateProjectionMatrix();
    }

    function setMorph(name, value) {
        const clamped = Math.max(0, Math.min(1, value));
        for (let i = 0; i < morphMeshes.length; i++) {
            const mesh = morphMeshes[i];
            const idx = mesh.morphTargetDictionary?.[name];
            if (idx !== undefined && mesh.morphTargetInfluences) {
                mesh.morphTargetInfluences[idx] = clamped;
            }
        }
    }

    function poseRelaxedSkeleton() {
        // ReadyPlayerMe / Mixamo arms rotate down to the sides along local X
        if (bones.LeftArm) {
            bones.LeftArm.rotation.x = 1.15;
            bones.LeftArm.rotation.z = -0.18;
        }
        if (bones.RightArm) {
            bones.RightArm.rotation.x = 1.15;
            bones.RightArm.rotation.z = 0.18;
        }
        if (bones.LeftForeArm) {
            bones.LeftForeArm.rotation.x = 0.12;
            bones.LeftForeArm.rotation.z = 0.08;
        }
        if (bones.RightForeArm) {
            bones.RightForeArm.rotation.x = 0.12;
            bones.RightForeArm.rotation.z = -0.08;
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
                }
                if (obj.isMesh) {
                    obj.frustumCulled = false;
                }
            });

            poseRelaxedSkeleton();
            model.updateMatrixWorld(true);

            // Compute exact head bone Y position so camera frames face/mouth accurately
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
            blinkPhase += dt * 7.2; // ~270ms full blink cycle
            if (blinkPhase >= 2.0) {
                blinkPhase = 0;
                blinkValue = 0;
                nextBlinkIn = 2.4 + Math.random() * 3.4;
            } else {
                blinkValue = blinkPhase <= 1.0 ? blinkPhase : (2.0 - blinkPhase);
            }
        } else {
            nextBlinkIn -= dt;
            if (nextBlinkIn <= 0) {
                blinkPhase = 0.01;
            }
        }
        setMorph('eyeBlinkLeft', blinkValue);
        setMorph('eyeBlinkRight', blinkValue);

        // Determine current speech energy (live desktop audio or preview voice)
        let rms = 0;
        let bass = 0;
        let mid = 0;
        let treble = 0;
        const audioFresh = (ts - lastAudioTs) < 280;
        if (audioFresh) {
            rms = targetRms;
            bass = targetBass;
            mid = targetMid;
            treble = targetTreble;
        } else if (speaking || hookState === 'talking' || hookState === 'tts_response') {
            // Expressive synthetic speech cadence for preview / fallback
            const syl = Math.max(0, Math.sin(elapsed * 11.5) * 0.55 + Math.sin(elapsed * 6.3 + 1.1) * 0.45);
            const phrase = 0.55 + 0.45 * Math.sin(elapsed * 2.4);
            rms = Math.min(1, syl * phrase * 1.15);
            bass = rms * (0.65 + 0.35 * Math.abs(Math.sin(elapsed * 4.1)));
            mid = rms * (0.7 + 0.3 * Math.abs(Math.cos(elapsed * 7.3)));
            treble = rms * (0.45 + 0.55 * Math.abs(Math.sin(elapsed * 13.7)));
        }

        const atk = Math.min(1, dt * 22);
        const rel = Math.min(1, dt * 11);
        smoothRms += (rms - smoothRms) * (rms > smoothRms ? atk : rel);
        smoothBass += (bass - smoothBass) * (bass > smoothBass ? atk : rel);
        smoothMid += (mid - smoothMid) * (mid > smoothMid ? atk : rel);
        smoothTreble += (treble - smoothTreble) * (treble > smoothTreble ? atk : rel);

        // Hyper-focused 3D mouth articulation across ARKit + Oculus Visemes
        const jaw = Math.min(0.88, smoothRms * 0.92 + smoothBass * 0.25);
        const aa = Math.min(0.85, Math.max(0, smoothMid * 0.85 + smoothBass * 0.35 - smoothTreble * 0.2));
        const oo = Math.min(0.8, Math.max(0, smoothBass * 0.95 - smoothMid * 0.25));
        const ee = Math.min(0.75, Math.max(0, smoothMid * 0.85 - smoothBass * 0.35));
        const ff = Math.min(0.7, Math.max(0, smoothTreble * 0.95 - smoothBass * 0.3));
        const funnel = Math.min(0.65, oo * 0.8);
        const pucker = Math.min(0.45, oo * 0.55);
        const smile = 0.08 + smoothRms * 0.16;

        setMorph('jawOpen', jaw);
        setMorph('mouthOpen', jaw * 0.72);
        setMorph('viseme_aa', aa);
        setMorph('viseme_O', oo);
        setMorph('viseme_E', ee);
        setMorph('viseme_FF', ff);
        setMorph('viseme_SS', ff * 0.65);
        setMorph('mouthFunnel', funnel);
        setMorph('mouthPucker', pucker);
        setMorph('mouthSmileLeft', smile);
        setMorph('mouthSmileRight', smile);
        setMorph('browInnerUp', Math.min(0.35, smoothRms * 0.28 + (hookState === 'listening' ? 0.18 : 0)));

        // Subtle skeleton idle breathing + head/neck life
        const talkNod = smoothRms * 0.06 * Math.sin(elapsed * 5.2);
        if (bones.Spine1) {
            bones.Spine1.rotation.x = Math.sin(elapsed * 1.45) * 0.018;
        }
        if (bones.Neck) {
            bones.Neck.rotation.y = Math.sin(elapsed * 0.65) * 0.055 + lookX * 0.14;
            bones.Neck.rotation.x = Math.sin(elapsed * 0.95) * 0.025 + talkNod + lookY * 0.08;
        }
        if (bones.Head) {
            bones.Head.rotation.y = Math.sin(elapsed * 0.52 + 0.7) * 0.065 + lookX * 0.18;
            bones.Head.rotation.z = Math.sin(elapsed * 0.43) * 0.032;
            bones.Head.rotation.x = Math.cos(elapsed * 0.82) * 0.022 + talkNod * 1.2 + lookY * 0.1;
        }

        renderer.render(scene, camera);
    }

    rafId = requestAnimationFrame(tick);

    return {
        canvas,
        setSpeaking(next) {
            speaking = Boolean(next);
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
            hookState = String(hook || 'idle').toLowerCase();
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
