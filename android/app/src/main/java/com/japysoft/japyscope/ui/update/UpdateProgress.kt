package com.japysoft.japyscope.ui.update

import kotlin.math.exp

enum class UpdateStep(val key: String, val title: String) {
    Apt("apt", "System packages (apt)"),
    Firmware("fw", "JapyScope firmware"),
    App("apk", "Android app"),
}

/** Share of the whole bar and typical duration of one phase of one step. */
private data class PhaseSpec(val weight: Float, val tauSeconds: Float)

private val PHASES: Map<UpdateStep, List<Pair<String, PhaseSpec>>> = mapOf(
    UpdateStep.Apt to listOf(
        "apt_checking" to PhaseSpec(5f, 15f),
        "apt_upgrading" to PhaseSpec(40f, 120f),
    ),
    UpdateStep.Firmware to listOf(
        "checking" to PhaseSpec(5f, 8f),
        "downloading" to PhaseSpec(15f, 30f),
        "downloading_venv" to PhaseSpec(0f, 1f),
        "installing" to PhaseSpec(25f, 90f),
    ),
    UpdateStep.App to listOf(
        "checking" to PhaseSpec(2f, 3f),
        "downloading" to PhaseSpec(8f, 10f),
    ),
)

/** The device reports phase changes, not a percentage, so the bar eases towards the end of the
 * current phase (never reaching it) and jumps to the next phase's start when the device moves on. */
fun estimateProgress(selected: List<UpdateStep>, step: UpdateStep?, phase: String, secondsInPhase: Float): Float {
    val steps = UpdateStep.entries.filter { it in selected }
    val total = steps.sumOf { s -> PHASES.getValue(s).sumOf { it.second.weight.toDouble() } }.toFloat()
    if (total <= 0f || step == null) return 0f
    var done = 0f
    for (s in steps) {
        for ((name, spec) in PHASES.getValue(s)) {
            if (s == step && name == phase) {
                val within = 1f - exp(-secondsInPhase.coerceAtLeast(0f) / spec.tauSeconds)
                return ((done + spec.weight * within * 0.95f) / total).coerceIn(0f, 0.99f)
            }
            done += spec.weight
        }
        if (s == step) return (done / total).coerceIn(0f, 0.99f)
    }
    return 0f
}

/** Small-print label for what the device is doing right now. */
fun phaseLabel(step: UpdateStep?, phase: String): String = when (step) {
    UpdateStep.Apt -> if (phase == "apt_upgrading") "Updating apt" else "Checking apt"
    UpdateStep.Firmware -> when (phase) {
        "downloading", "downloading_venv" -> "Downloading japyscope-fw"
        "installing" -> "Updating japyscope-fw"
        else -> "Checking japyscope-fw"
    }
    UpdateStep.App -> if (phase == "downloading") "Updating app" else "Checking app"
    null -> "Starting"
}
