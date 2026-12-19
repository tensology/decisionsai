"""Build the continuous 7.00s (168f @ 24fps) 3D Blender blockout for DecisionsAI Intro.

Produces:
  - DecisionsAI_Intro_Blockout.blend
  - stage_empty_gray.png (empty stage grayscale framing for @stage reference generation)
  - DecisionsAI_Intro_Blockout_7s.mp4 (exact 7.00s silent @vid1 for Seedance 2.5)
  - beat1_oracle.png .. beat5_lockup.png (individual beat proof stills)
"""
import math
import os
import bpy
from mathutils import Vector

OUT_DIR = "/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI/output/intro_v2_blockout"
os.makedirs(OUT_DIR, exist_ok=True)

FPS = 24
TOTAL_FRAMES = 168  # Exact 7.00s for Seedance 2.5 integer duration matching


def reset_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.engine = "BLENDER_EEVEE"
    scene.render.fps = FPS
    scene.frame_start = 1
    scene.frame_end = TOTAL_FRAMES
    scene.render.resolution_x = 1280
    scene.render.resolution_y = 720
    scene.render.resolution_percentage = 100
    scene.view_settings.view_transform = "Standard"

    # Dark studio world so color-coded proxies pop clearly
    world = bpy.data.worlds.new("BlockoutWorld")
    scene.world = world
    world.use_nodes = True
    bg = world.node_tree.nodes.get("Background")
    if bg:
        bg.inputs[0].default_value = (0.04, 0.045, 0.06, 1.0)
        bg.inputs[1].default_value = 1.0
    return scene


def make_mat(name, color, emission=0.0, roughness=0.4, striped=False):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.inputs["Roughness"].default_value = roughness
    if emission > 0:
        bsdf.inputs["Emission Color"].default_value = (*color, 1.0)
        bsdf.inputs["Emission Strength"].default_value = emission

    if striped:
        tex_coord = nt.nodes.new("ShaderNodeTexCoord")
        wave = nt.nodes.new("ShaderNodeTexWave")
        wave.wave_type = "BANDS"
        wave.bands_direction = "DIAGONAL"
        wave.inputs["Scale"].default_value = 4.5
        ramp = nt.nodes.new("ShaderNodeValToRGB")
        ramp.color_ramp.interpolation = "CONSTANT"
        ramp.color_ramp.elements[0].position = 0.0
        ramp.color_ramp.elements[0].color = (0.85, 0.1, 0.1, 1.0)  # Red stripe
        ramp.color_ramp.elements[1].position = 0.5
        ramp.color_ramp.elements[1].color = (0.06, 0.06, 0.06, 1.0)  # Black stripe
        nt.links.new(tex_coord.outputs["Object"], wave.inputs["Vector"])
        nt.links.new(wave.outputs["Fac"], ramp.inputs["Fac"])
        nt.links.new(ramp.outputs["Color"], bsdf.inputs["Base Color"])
    else:
        bsdf.inputs["Base Color"].default_value = (*color, 1.0)

    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    return mat


def add_stage():
    # Reflective obsidian-gray floor + curved dark backdrop
    bpy.ops.mesh.primitive_plane_add(size=40, location=(0, 0, 0))
    floor = bpy.context.active_object
    floor.name = "Stage_Floor"
    floor_mat = make_mat("Mat_Floor", (0.12, 0.13, 0.16), roughness=0.18)
    floor.data.materials.append(floor_mat)

    # Subtle horizon grid reference lines (very dark gray) so camera motion reads clearly
    bpy.ops.mesh.primitive_plane_add(size=40, location=(0, 12, 10), rotation=(math.radians(90), 0, 0))
    wall = bpy.context.active_object
    wall.name = "Stage_Backwall"
    wall.data.materials.append(make_mat("Mat_Wall", (0.05, 0.055, 0.07), roughness=0.9))

    # Clean studio key + rim lights
    bpy.ops.object.light_add(type="AREA", location=(-4, -5, 6))
    key = bpy.context.active_object
    key.data.energy = 600
    key.data.size = 5
    key.rotation_euler = (math.radians(50), 0, math.radians(-35))

    bpy.ops.object.light_add(type="AREA", location=(4, 4, 4))
    rim = bpy.context.active_object
    rim.data.energy = 450
    rim.data.size = 4
    rim.rotation_euler = (math.radians(120), 0, math.radians(140))

    return floor, wall


def add_oracle():
    root = bpy.data.objects.new("Oracle_Root", None)
    bpy.context.collection.objects.link(root)

    mat_core = make_mat("Mat_Oracle_Core", (0.0, 0.85, 1.0), emission=3.5, roughness=0.1)
    mat_ring = make_mat("Mat_Oracle_Ring", (0.2, 0.95, 1.0), emission=2.5, roughness=0.2)
    mat_burst = make_mat("Mat_Burst_Ring", (1.0, 0.55, 0.05), emission=4.0, roughness=0.2)

    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.58, segments=32, ring_count=16, location=(0, 0, 0))
    core = bpy.context.active_object
    core.name = "Oracle_Core"
    core.data.materials.append(mat_core)
    core.parent = root

    bpy.ops.mesh.primitive_torus_add(major_radius=0.82, minor_radius=0.035, location=(0, 0, 0))
    ring1 = bpy.context.active_object
    ring1.name = "Oracle_Ring_1"
    ring1.data.materials.append(mat_ring)
    ring1.parent = root

    bpy.ops.mesh.primitive_torus_add(major_radius=0.92, minor_radius=0.025, location=(0, 0, 0), rotation=(math.radians(65), math.radians(30), 0))
    ring2 = bpy.context.active_object
    ring2.name = "Oracle_Ring_2"
    ring2.data.materials.append(mat_ring)
    ring2.parent = root

    # Explosion shockwave ring (only scales out at breakthrough F42-F56)
    bpy.ops.mesh.primitive_torus_add(major_radius=0.65, minor_radius=0.06, location=(0, 0, 0), rotation=(math.radians(90), 0, 0))
    burst = bpy.context.active_object
    burst.name = "Oracle_Burst_Ring"
    burst.data.materials.append(mat_burst)
    burst.parent = root

    return root, ring1, ring2, burst


def add_llama_proxy():
    """Articulated color-coded Llama proxy:
    - Red/black striped torso, legs, neck, head
    - White directional eyes + green headphones + orange visor sunglasses + articulated lower jaw
    - Compact cute proportions matching assets/img/llama.png
    """
    mat_body = make_mat("Mat_Llama_Striped", (0.85, 0.1, 0.1), striped=True, roughness=0.5)
    mat_eye = make_mat("Mat_Llama_Eye", (0.98, 0.98, 0.98), emission=0.3, roughness=0.2)
    mat_hp = make_mat("Mat_Llama_Headphones", (0.1, 0.9, 0.2), emission=0.8, roughness=0.3)
    mat_glasses = make_mat("Mat_Llama_Glasses", (1.0, 0.45, 0.05), emission=0.6, roughness=0.2)
    mat_mouth = make_mat("Mat_Llama_Mouth", (0.95, 0.85, 0.1), emission=0.5, roughness=0.3)

    root = bpy.data.objects.new("Llama_Root", None)
    bpy.context.collection.objects.link(root)

    # Torso pivot (for landing dip & rear-strike arch)
    torso_piv = bpy.data.objects.new("Llama_Torso_Pivot", None)
    bpy.context.collection.objects.link(torso_piv)
    torso_piv.parent = root
    torso_piv.location = (0, 0, 0.72)

    # Compact rounded torso (extends along Y: front = -Y, rear = +Y)
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.42, location=(0, 0.12, 0.0))
    torso = bpy.context.active_object
    torso.name = "Llama_Torso"
    torso.scale = (0.82, 1.35, 0.88)
    torso.data.materials.append(mat_body)
    torso.parent = torso_piv

    # Tail tuft at rear (+Y)
    bpy.ops.mesh.primitive_cone_add(radius1=0.14, depth=0.26, location=(0, 0.72, 0.15), rotation=(math.radians(55), 0, 0))
    tail = bpy.context.active_object
    tail.name = "Llama_Tail"
    tail.data.materials.append(mat_body)
    tail.parent = torso_piv

    # 4 legs
    leg_coords = [(-0.2, -0.22, -0.36), (0.2, -0.22, -0.36), (-0.2, 0.46, -0.36), (0.2, 0.46, -0.36)]
    for idx, (lx, ly, lz) in enumerate(leg_coords):
        bpy.ops.mesh.primitive_cylinder_add(radius=0.09, depth=0.72, location=(lx, ly, lz))
        leg = bpy.context.active_object
        leg.name = f"Llama_Leg_{idx+1}"
        leg.data.materials.append(mat_body)
        leg.parent = torso_piv

    # Neck + Head pivot (compact neck, not giraffe-long!)
    neck_piv = bpy.data.objects.new("Llama_Neck_Pivot", None)
    bpy.context.collection.objects.link(neck_piv)
    neck_piv.parent = torso_piv
    neck_piv.location = (0, -0.28, 0.22)

    bpy.ops.mesh.primitive_cylinder_add(radius=0.21, depth=0.58, location=(0, -0.02, 0.28))
    neck = bpy.context.active_object
    neck.name = "Llama_Neck"
    neck.data.materials.append(mat_body)
    neck.parent = neck_piv

    head_piv = bpy.data.objects.new("Llama_Head_Pivot", None)
    bpy.context.collection.objects.link(head_piv)
    head_piv.parent = neck_piv
    head_piv.location = (0, -0.04, 0.62)

    # Cranium
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.29, location=(0, 0, 0.05))
    head = bpy.context.active_object
    head.name = "Llama_Head"
    head.scale = (0.95, 1.05, 1.0)
    head.data.materials.append(mat_body)
    head.parent = head_piv

    # Upper snout (faces -Y)
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.14, location=(0, -0.26, 0.0))
    snout = bpy.context.active_object
    snout.name = "Llama_Upper_Snout"
    snout.scale = (0.9, 1.25, 0.72)
    snout.data.materials.append(mat_body)
    snout.parent = head_piv

    # Articulated Lower Jaw pivot (opens ONLY during scream F112-F138!)
    jaw_piv = bpy.data.objects.new("Llama_Jaw_Pivot", None)
    bpy.context.collection.objects.link(jaw_piv)
    jaw_piv.parent = head_piv
    jaw_piv.location = (0, -0.10, -0.09)

    bpy.ops.mesh.primitive_cube_add(size=0.18, location=(0, -0.14, -0.04))
    jaw = bpy.context.active_object
    jaw.name = "Llama_Lower_Jaw"
    jaw.scale = (0.85, 1.3, 0.45)
    jaw.data.materials.append(mat_mouth)
    jaw.parent = jaw_piv

    # Ears
    for side, sx in [("L", -0.18), ("R", 0.18)]:
        bpy.ops.mesh.primitive_cone_add(radius1=0.07, depth=0.34, location=(sx, 0.04, 0.38), rotation=(0, math.radians(-18 if sx < 0 else 18), 0))
        ear = bpy.context.active_object
        ear.name = f"Llama_Ear_{side}"
        ear.data.materials.append(mat_body)
        ear.parent = head_piv

    # Eyes (facing -Y)
    for side, sx in [("L", -0.11), ("R", 0.11)]:
        bpy.ops.mesh.primitive_uv_sphere_add(radius=0.055, location=(sx, -0.24, 0.11))
        eye = bpy.context.active_object
        eye.name = f"Llama_Eye_{side}"
        eye.data.materials.append(mat_eye)
        eye.parent = head_piv

    # Sunglasses visor proxy (orange)
    bpy.ops.mesh.primitive_cube_add(size=0.1, location=(0, -0.29, 0.11))
    glasses = bpy.context.active_object
    glasses.name = "Llama_Glasses"
    glasses.scale = (3.4, 0.4, 1.1)
    glasses.data.materials.append(mat_glasses)
    glasses.parent = head_piv

    # Headphones (green arc + ear cups)
    bpy.ops.mesh.primitive_torus_add(major_radius=0.33, minor_radius=0.038, location=(0, 0.0, 0.08), rotation=(math.radians(90), 0, 0))
    band = bpy.context.active_object
    band.name = "Llama_HP_Band"
    band.data.materials.append(mat_hp)
    band.parent = head_piv

    for side, sx in [("L", -0.32), ("R", 0.32)]:
        bpy.ops.mesh.primitive_cylinder_add(radius=0.11, depth=0.09, location=(sx, 0.0, 0.06), rotation=(0, math.radians(90), 0))
        cup = bpy.context.active_object
        cup.name = f"Llama_HP_Cup_{side}"
        cup.data.materials.append(mat_hp)
        cup.parent = head_piv

    return root, torso_piv, neck_piv, head_piv, jaw_piv


def add_electric_whip():
    """Continuous 3D spline ribbon (bright magenta) + leading spark orb (yellow-white)
    tracking the exact physical cause-and-effect path:
      Oracle -> wrap -> around Llama flank -> behind Llama -> INTO rear/lower back -> up spine -> crackling around head/shoulders -> settles back to Oracle & right side.
    """
    curve_data = bpy.data.curves.new("Whip_Curve", type="CURVE")
    curve_data.dimensions = "3D"
    curve_data.bevel_depth = 0.055
    curve_data.bevel_resolution = 4
    curve_data.fill_mode = "FULL"

    spline = curve_data.splines.new("NURBS")
    spline.use_endpoint_u = True
    spline.order_u = 4
    # 16 control points tracing the continuous path from Oracle (0, 0.9, 1.5)
    # around Llama at (0, -1.35, 0..1.6), behind rear (0, -0.65, 0.72), up spine, around head, out right
    pts = [
        (0.0, 0.90, 1.50),    # 0: Oracle center
        (0.85, 0.65, 1.55),   # 1: Coil right around Oracle
        (0.95, -0.35, 1.30),  # 2: Sweeping forward right
        (0.70, -1.75, 1.15),  # 3: Whipping around front-right of Llama
        (-0.75, -1.85, 1.05), # 4: Crossing front-left of Llama
        (-0.95, -1.10, 0.95), # 5: Sweeping back along left flank
        (-0.55, -0.45, 0.80), # 6: Looping behind Llama's rear
        (0.0, -0.58, 0.72),   # 7: STRIKE POINT -> straight into Llama's rear!
        (0.0, -1.05, 0.88),   # 8: Inside lower back / spine
        (0.0, -1.42, 1.15),   # 9: Surging up upper back / neck
        (0.28, -1.52, 1.50),  # 10: Crackling right headphone
        (-0.28, -1.52, 1.55), # 11: Crackling left headphone
        (0.0, -1.65, 1.48),   # 12: Flare around screaming face
        (0.55, -1.15, 1.35),  # 13: Releasing back toward Oracle
        (1.45, -0.50, 1.20),  # 14: Flowing smoothly across right negative space
        (3.20, -0.40, 1.15),  # 15: Trailing tail across right side
    ]
    spline.points.add(len(pts) - 1)
    for i, (x, y, z) in enumerate(pts):
        spline.points[i].co = (x, y, z, 1.0)

    whip_obj = bpy.data.objects.new("Electric_Whip_Spline", curve_data)
    bpy.context.collection.objects.link(whip_obj)
    mat_whip = make_mat("Mat_Electric_Whip", (1.0, 0.08, 0.65), emission=5.0, roughness=0.1)
    whip_obj.data.materials.append(mat_whip)

    # Surge aura ring around Llama torso/neck that glows continuously from rear strike (F92) through scream (F138)
    bpy.ops.mesh.primitive_torus_add(major_radius=0.52, minor_radius=0.04, location=(0, -1.35, 1.15), rotation=(math.radians(25), math.radians(15), 0))
    aura = bpy.context.active_object
    aura.name = "Llama_Electric_Aura"
    aura.data.materials.append(make_mat("Mat_Electric_Aura", (0.0, 0.95, 1.0), emission=6.0, roughness=0.1))

    return whip_obj, curve_data, aura


def key(obj, prop, val, frame):
    setattr(obj, prop, val)
    obj.keyframe_insert(data_path=prop, frame=frame)


def animate_scene(oracle_root, ring1, ring2, burst, llama_root, torso_piv, neck_piv, head_piv, jaw_piv, whip_obj, curve_data, aura):
    # --- 1. ORACLE ANIMATION ---
    # F1-F4: invisible pinpoint -> F42: full living orb at (0, 0, 1.35)
    key(oracle_root, "location", (0.0, 0.0, 1.35), 1)
    key(oracle_root, "scale", (0.01, 0.01, 0.01), 1)
    key(oracle_root, "scale", (0.08, 0.08, 0.08), 6)
    key(oracle_root, "scale", (1.0, 1.0, 1.0), 38)
    key(oracle_root, "scale", (1.18, 1.18, 1.18), 42)  # Swell right before impact

    # F42-F56: Llama bursts through; Oracle reforms behind him at (0, 0.9, 1.5)
    key(oracle_root, "location", (0.0, 0.0, 1.35), 42)
    key(oracle_root, "location", (0.0, 0.90, 1.50), 56)
    key(oracle_root, "scale", (0.72, 0.72, 0.72), 46)
    key(oracle_root, "scale", (1.0, 1.0, 1.0), 58)

    # F138-F168: Smooth settle to hero lockup position (behind/right of Llama, leaving right half clean)
    key(oracle_root, "location", (0.0, 0.90, 1.50), 138)
    key(oracle_root, "location", (-0.30, 0.45, 1.45), 160)
    key(oracle_root, "location", (-0.30, 0.45, 1.45), 168)
    key(oracle_root, "scale", (1.0, 1.0, 1.0), 138)
    key(oracle_root, "scale", (0.88, 0.88, 0.88), 160)
    key(oracle_root, "scale", (0.88, 0.88, 0.88), 168)

    # Continuous living ring rotation
    key(ring1, "rotation_euler", (0.0, 0.0, 0.0), 1)
    key(ring1, "rotation_euler", (math.radians(360), math.radians(180), math.radians(540)), 168)
    key(ring2, "rotation_euler", (math.radians(65), math.radians(30), 0.0), 1)
    key(ring2, "rotation_euler", (math.radians(-295), math.radians(390), math.radians(-360)), 168)

    # Burst shockwave ring ONLY at F42-F56
    key(burst, "scale", (0.001, 0.001, 0.001), 1)
    key(burst, "scale", (0.001, 0.001, 0.001), 41)
    key(burst, "scale", (1.0, 1.0, 1.0), 43)
    key(burst, "scale", (4.5, 4.5, 4.5), 54)
    key(burst, "scale", (0.001, 0.001, 0.001), 56)

    # --- 2. LLAMA ANIMATION (ONE CONTINUOUS CAUSE-AND-EFFECT ARC) ---
    # Hidden behind Oracle until F41, bursts straight through at F42-F54
    key(llama_root, "scale", (0.001, 0.001, 0.001), 1)
    key(llama_root, "scale", (0.001, 0.001, 0.001), 40)
    key(llama_root, "location", (0.0, 0.35, 0.85), 41)
    key(llama_root, "scale", (0.45, 0.45, 0.45), 41)
    key(llama_root, "location", (0.0, -0.35, 0.70), 45)
    key(llama_root, "scale", (1.0, 1.0, 1.0), 46)
    key(llama_root, "location", (0.0, -1.35, 0.0), 54)  # Lands solidly on floor
    key(llama_root, "location", (0.0, -1.35, 0.0), 138)
    # Settle smoothly to left-third hero stance (X=-1.45) for final DecisionsAI logo lockup
    key(llama_root, "location", (-1.45, -1.15, 0.0), 160)
    key(llama_root, "location", (-1.45, -1.15, 0.0), 168)

    # Torso landing dip (F54-F60), then REAR STRIKE JOLT (F92-F106), then scream arch (F115-F136), then relaxed stance
    key(torso_piv, "location", (0.0, 0.0, 0.72), 46)
    key(torso_piv, "location", (0.0, 0.0, 0.56), 55)  # Absorb landing once
    key(torso_piv, "location", (0.0, 0.0, 0.72), 62)
    key(torso_piv, "location", (0.0, 0.0, 0.72), 91)
    key(torso_piv, "location", (0.0, -0.08, 0.90), 95)  # Jolt upward on rear strike!
    key(torso_piv, "location", (0.0, -0.04, 0.82), 115)
    key(torso_piv, "location", (0.0, 0.0, 0.72), 142)

    key(torso_piv, "rotation_euler", (0.0, 0.0, 0.0), 91)
    key(torso_piv, "rotation_euler", (math.radians(-14), 0.0, 0.0), 95)  # Back arches forward from rear jolt
    key(torso_piv, "rotation_euler", (math.radians(-8), 0.0, 0.0), 132)
    key(torso_piv, "rotation_euler", (0.0, 0.0, 0.0), 144)

    # Head tracking: cool smirk -> glances back as whip nears -> snaps forward to camera for ONE scream -> cool smirk
    key(head_piv, "rotation_euler", (0.0, 0.0, 0.0), 54)
    key(head_piv, "rotation_euler", (0.0, 0.0, math.radians(-22)), 76)  # Watches whip pass flank
    key(head_piv, "rotation_euler", (math.radians(15), 0.0, math.radians(18)), 94)  # Startled jolt!
    key(head_piv, "rotation_euler", (math.radians(18), 0.0, 0.0), 115)  # Head thrown back/forward to camera
    key(head_piv, "rotation_euler", (math.radians(22), 0.0, 0.0), 130)  # Scream apex
    key(head_piv, "rotation_euler", (0.0, 0.0, math.radians(-10)), 148)  # Recovered cool angle toward right logo
    key(head_piv, "rotation_euler", (0.0, 0.0, math.radians(-10)), 168)

    # JAW RIG: STRICTLY ONE SCREAM (F112 -> F115 wide open -> F132 hold -> F138 closed)
    key(jaw_piv, "rotation_euler", (0.0, 0.0, 0.0), 1)
    key(jaw_piv, "rotation_euler", (0.0, 0.0, 0.0), 111)
    key(jaw_piv, "rotation_euler", (math.radians(-48), 0.0, 0.0), 116)  # Wide open scream!
    key(jaw_piv, "rotation_euler", (math.radians(-52), 0.0, 0.0), 132)  # Peak scream hold
    key(jaw_piv, "rotation_euler", (0.0, 0.0, 0.0), 139)  # Clean close
    key(jaw_piv, "rotation_euler", (0.0, 0.0, 0.0), 168)

    # --- 3. ELECTRIC AUDIO WHIP (CONTINUOUS HANDOFF, NEVER VANISHES!) ---
    # Bevel factor animates the energy growing smoothly out of Oracle -> wrapping -> striking rear -> surging -> settling
    key(curve_data, "bevel_factor_start", 0.0, 1)
    key(curve_data, "bevel_factor_end", 0.0, 1)
    key(curve_data, "bevel_factor_end", 0.0, 61)
    key(curve_data, "bevel_factor_end", 0.25, 72)   # Erupts from Oracle & wraps front-right
    key(curve_data, "bevel_factor_end", 0.45, 84)   # Whips behind left flank
    key(curve_data, "bevel_factor_end", 0.52, 92)   # STRIKES REAR / LOWER BACK!
    key(curve_data, "bevel_factor_start", 0.08, 92)
    key(curve_data, "bevel_factor_end", 0.80, 115)  # Surges up spine & around head/headphones!
    key(curve_data, "bevel_factor_start", 0.38, 115)
    key(curve_data, "bevel_factor_end", 0.88, 134)  # Peak crackle around screaming llama
    key(curve_data, "bevel_factor_start", 0.55, 134)
    key(curve_data, "bevel_factor_end", 1.00, 158)  # Settles smoothly off fur into clean hero ribbon across right
    key(curve_data, "bevel_factor_start", 0.78, 158)
    key(curve_data, "bevel_factor_end", 1.00, 168)
    key(curve_data, "bevel_factor_start", 0.80, 168)

    # Active electric aura around Llama neck/shoulders (behind face, never blocking mouth!)
    key(aura, "scale", (0.001, 0.001, 0.001), 1)
    key(aura, "scale", (0.001, 0.001, 0.001), 91)
    key(aura, "location", (0.0, -0.95, 0.85), 92)   # Ignites at rear/lower back
    key(aura, "scale", (0.65, 0.65, 0.65), 94)
    key(aura, "location", (0.0, -1.10, 1.32), 115)  # Rises behind shoulders/neck for scream (clear of face!)
    key(aura, "scale", (1.15, 1.15, 1.15), 124)
    key(aura, "rotation_euler", (math.radians(75), 0.0, 0.0), 92)
    key(aura, "rotation_euler", (math.radians(80), math.radians(180), math.radians(360)), 140)
    key(aura, "scale", (0.001, 0.001, 0.001), 144)


def add_and_animate_camera():
    # Camera target empty so camera always aims smoothly and dead-level
    target = bpy.data.objects.new("Cam_Target", None)
    bpy.context.collection.objects.link(target)

    bpy.ops.object.camera_add(location=(0.0, -6.2, 1.35))
    cam = bpy.context.active_object
    cam.name = "MainCamera"
    bpy.context.scene.camera = cam

    track = cam.constraints.new(type="TRACK_TO")
    track.target = target
    track.track_axis = "TRACK_NEGATIVE_Z"
    track.up_axis = "UP_Y"

    # Target track: Oracle -> Llama landing -> Llama rear strike -> Llama face scream -> Hero lockup center
    key(target, "location", (0.0, 0.0, 1.25), 1)
    key(target, "location", (0.0, 0.0, 1.25), 42)
    key(target, "location", (0.0, -1.15, 1.15), 54)
    key(target, "location", (0.0, -0.85, 1.10), 92)   # Frame full Llama + rear strike + Oracle cleanly
    key(target, "location", (0.0, -1.35, 1.52), 115)  # Lock onto full head + headphones + open jaw
    key(target, "location", (0.0, -1.35, 1.52), 134)
    key(target, "location", (0.20, -0.70, 1.15), 160) # Frame full Llama on left + Oracle + clean right space for logo
    key(target, "location", (0.20, -0.70, 1.15), 168)

    # Single continuous theatrical camera path (NO cuts!)
    # Beat 1: Push in on Oracle
    key(cam, "location", (0.0, -6.4, 1.35), 1)
    key(cam, "location", (0.0, -4.8, 1.35), 41)
    # Beat 2: Recoil smoothly on breakthrough impact so full Llama + bursting Oracle fit with headroom
    key(cam, "location", (0.0, -5.9, 1.35), 54)
    # Beat 3: Theatrical orbit around Llama's flank so rear-strike is unmistakably visible with full headroom
    key(cam, "location", (3.2, -4.1, 1.65), 74)
    key(cam, "location", (4.1, -0.5, 1.70), 92)       # Wide side-rear 3/4 view of whip hitting rear/back!
    # Beat 4: Dramatic theatrical sweep back to clean hero front-3/4 close-up for the scream
    key(cam, "location", (2.1, -3.9, 1.65), 107)
    key(cam, "location", (0.20, -4.45, 1.58), 116)    # Clean hero close-up: full head, ears, jaw, shoulders
    key(cam, "location", (-0.15, -4.25, 1.58), 134)   # Hold through scream apex
    # Beat 5: Smooth dolly-back to clean wide hero lockup (full Llama left + Oracle + right space for logo)
    key(cam, "location", (0.20, -6.85, 1.35), 160)
    key(cam, "location", (0.20, -6.85, 1.35), 168)

    # Focal length progression (35mm -> 44mm -> 34mm -> 42mm scream -> 36mm hero lockup)
    key(cam.data, "lens", 35.0, 1)
    key(cam.data, "lens", 44.0, 41)
    key(cam.data, "lens", 34.0, 56)
    key(cam.data, "lens", 32.0, 94)
    key(cam.data, "lens", 42.0, 116)
    key(cam.data, "lens", 42.0, 134)
    key(cam.data, "lens", 36.0, 160)
    key(cam.data, "lens", 36.0, 168)

    return cam


def main():
    scene = reset_scene()
    add_stage()
    oracle_root, ring1, ring2, burst = add_oracle()
    llama_root, torso_piv, neck_piv, head_piv, jaw_piv = add_llama_proxy()
    whip_obj, curve_data, aura = add_electric_whip()
    animate_scene(oracle_root, ring1, ring2, burst, llama_root, torso_piv, neck_piv, head_piv, jaw_piv, whip_obj, curve_data, aura)
    add_and_animate_camera()

    # Save .blend file for iterative frame-by-frame tweaks
    blend_path = os.path.join(OUT_DIR, "DecisionsAI_Intro_Blockout.blend")
    bpy.ops.wm.save_as_mainfile(filepath=blend_path)

    # 1. Render empty grayscale stage frame (hide characters/props at F1) for @stage reference generation
    scene.frame_set(1)
    oracle_root.hide_render = True
    llama_root.hide_render = True
    whip_obj.hide_render = True
    aura.hide_render = True
    scene.render.image_settings.file_format = "PNG"
    scene.render.filepath = os.path.join(OUT_DIR, "stage_empty_gray.png")
    bpy.ops.render.render(write_still=True)

    # Unhide all for full blockout render
    oracle_root.hide_render = False
    llama_root.hide_render = False
    whip_obj.hide_render = False
    aura.hide_render = False

    # 2. Render 5 key beat proof stills for direct visual inspection
    proofs = [
        (36, "beat1_oracle.png"),
        (48, "beat2_burst.png"),
        (93, "beat3_whip_rear.png"),
        (124, "beat4_scream.png"),
        (164, "beat5_lockup.png"),
    ]
    for fnum, fname in proofs:
        scene.frame_set(fnum)
        scene.render.filepath = os.path.join(OUT_DIR, fname)
        bpy.ops.render.render(write_still=True)

    # 3. Render full continuous 168-frame (7.00s) PNG sequence for clean FFmpeg H.264 encode
    frames_dir = os.path.join(OUT_DIR, "frames")
    os.makedirs(frames_dir, exist_ok=True)
    scene.render.image_settings.file_format = "PNG"
    scene.render.filepath = os.path.join(frames_dir, "frame_")
    bpy.ops.render.render(animation=True)
    print("DONE:", OUT_DIR)


if __name__ == "__main__":
    main()
