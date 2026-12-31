# Desktop character animation standard

Use the shipped Hayley clips as the human gesture reference. For animal and masked characters, adapt the action to the anatomy and preserve the mask or muzzle. Oracle and Mist use separate renderers.

## Direction for the 14 event hooks

Each hook needs its own performance. At 112 pixels the viewer should be able to tell what the character is doing from posture, gaze and limb movement. A blinking portrait with an icon, a moving badge, a floating prop, a camera move or an image warp fails this check. When a prop matters, the character must hold it or interact with it.

| Hook | Readable pose and motion |
| --- | --- |
| idle | Relaxed shoulders rise and settle with breathing. Blink and shift attention naturally. |
| hands_free_listening | Cup a hand behind the ear and lean toward the sound. |
| ptt_active | Press the ear with one fingertip, hold briefly and release. |
| dictation | Invite the speaker to continue with one open palm and the other hand at the chest. |
| ticket_dictation | Indicate a particular place on a small ticket while looking at it. |
| recording_action | Raise a recorder and press its control. |
| file_drop_success | Celebrate with a small tug on a balloon string and a buoyant follow-through. |
| talking | Bring the hands together in a heart below the face. Keep the mouth clear. |
| tts_response | Offer an open palm in a conversational sweep. Keep the mouth clear. |
| running_action | Look down and type on a laptop with both hands. |
| running_step_runner | Track successive rows of a checklist with a finger and the eyes. |
| snippet_copied | Acknowledge the copy with a thumbs-up alongside a clipboard. |
| thinking | Rest a finger under the chin, tilt the head and glance upward. |
| needs_attention | Raise an open hand and wave from the wrist. |

## Production

1. Lock the character design, framing, lighting and outline. Use a square canvas, a fixed camera and enough margin for the gesture. Keep the background flat chroma green, including gaps between limbs, hair and props. For Jack, preserve the clear glasses, grey beard and patterned shirt. Exclude books, shelving, scenery and badges.
2. Use an approved character reference for each motion take. Give the action time to start, reach a clear pose, hold and settle. Match the first and last poses for loops. Use silent footage. Record the provider, model, settings, job ID and cost. Check the job history before retrying any ambiguous submission.
3. Supply a separate silent VP9 WebM for every hook. Use the hook name with underscores replaced by hyphens. Target 512 by 512 at 24 fps with the skin's green key. Preserve cadence and clean the edges without removing garment colours. Keep live speech on the shared phoneme clock with the character's own mouth layers. Check the clip that actually plays, including any base animation override.

## Release checks

- Decode every clip in WebMPlayer. Inspect the starting pose, action peak, recovery and loop join. Watch repeated cycles at normal speed. Reject sudden resets, jitter, deformed hands, duplicate limbs, changing identity, stray symbols or cropped gestures.
- Inspect transparency on light, dark and magenta. Check arm gaps, edges of the hair, glasses, beard, hands and props.
- Check both speaking hooks at 112 and 256 pixels with closed, open, spread and rounded sounds. Reject baked speech competing with the overlay, a second jaw, colour flashes or tracking drift.
- Run the skin configuration, discovery, speech and playback tests. Check that each file contains meaningful motion outside the face. File counts and pixel differences alone cannot certify a gesture.
