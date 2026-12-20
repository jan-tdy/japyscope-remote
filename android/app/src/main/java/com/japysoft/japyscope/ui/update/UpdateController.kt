package com.japysoft.japyscope.ui.update

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.provider.Settings
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import com.japysoft.japyscope.BuildConfig
import com.japysoft.japyscope.data.api.ApiResult
import com.japysoft.japyscope.data.api.JapyRepository
import com.japysoft.japyscope.data.fetchDeviceAppVersion
import com.japysoft.japyscope.discovery.JapyDevice
import com.japysoft.japyscope.ui.downloadAndInstall
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

data class UpdateUiState(
    val selected: List<UpdateStep>,
    val label: String,
    val progress: Float,
    val completed: List<UpdateStep>,
    val minimized: Boolean = false,
    val finished: Boolean = false,
    val error: String? = null,
    val note: String? = null,
)

private const val POLL_MS = 2_000L
private const val NEVER_STARTED_MS = 30_000L
private const val DEVICE_GONE_MS = 4 * 60_000L
private const val UPDATE_MAX_MS = 45 * 60_000L

/** Runs an update in the app's own scope, so it keeps going while the user browses other tabs.
 * Steps run in the order apt, japyscope-fw, app. */
class UpdateController(
    private val repository: JapyRepository,
    private val device: JapyDevice,
    private val appContext: Context,
    private val scope: CoroutineScope,
) {
    var state by mutableStateOf<UpdateUiState?>(null)
        private set

    private var job: Job? = null

    val running: Boolean get() = state?.let { !it.finished } ?: false

    fun minimize() { state = state?.copy(minimized = true) }
    fun expand() { state = state?.copy(minimized = false) }
    fun dismiss() { if (state?.finished == true) state = null }

    fun start(selected: Set<UpdateStep>) {
        if (running || selected.isEmpty()) return
        val steps = UpdateStep.entries.filter { it in selected }
        state = UpdateUiState(steps, phaseLabel(null, ""), 0f, emptyList())
        job = scope.launch { run(steps) }
    }

    private fun publish(steps: List<UpdateStep>, step: UpdateStep, phase: String, sinceMs: Long, done: List<UpdateStep>) {
        val current = state ?: return
        val estimated = estimateProgress(steps, step, phase, sinceMs / 1000f)
        state = current.copy(label = phaseLabel(step, phase), progress = maxOf(current.progress, estimated), completed = done)
    }

    private fun fail(message: String) {
        state = state?.copy(finished = true, error = message, label = "Update failed", minimized = false)
    }

    private suspend fun run(steps: List<UpdateStep>) {
        val done = mutableListOf<UpdateStep>()
        val deviceSteps = steps.filter { it != UpdateStep.App }
        var note: String? = null

        if (deviceSteps.isNotEmpty()) {
            val baselineStatus = (repository.fetchUpdateStatus() as? ApiResult.Success)?.value
            val baseline = baselineStatus?.resultAt.orEmpty()
            // Without a baseline an old result can't be told from a new one, so wait to see it run first.
            val baselineKnown = baselineStatus != null
            when (val started = repository.startUpdate(deviceSteps.map { it.key })) {
                is ApiResult.Failure -> return fail(started.message)
                is ApiResult.Success -> Unit
            }
            var phaseKey = ""
            var phaseSince = System.currentTimeMillis()
            val startedAt = phaseSince
            var seenRunning = false
            var lastContact = phaseSince
            while (true) {
                delay(POLL_MS)
                val now = System.currentTimeMillis()
                if (now - startedAt > UPDATE_MAX_MS) return fail("The update is taking too long; check the device.")
                when (val result = repository.fetchUpdateStatus()) {
                    is ApiResult.Failure -> {
                        // The Web UI restarts itself while the new release goes live.
                        val step = UpdateStep.Firmware.takeIf { it in deviceSteps }
                        state = state?.copy(label = if (step != null) "Restarting services" else phaseLabel(null, ""))
                        if (now - lastContact > DEVICE_GONE_MS) return fail("Lost contact with the device.")
                    }
                    is ApiResult.Success -> {
                        lastContact = now
                        val status = result.value
                        if (status.running) seenRunning = true
                        if (!status.running && status.resultAt != baseline && (baselineKnown || seenRunning)) {
                            if (status.result == "failed") return fail(status.error.ifBlank { "The device update failed." })
                            if (status.aptError.isNotBlank()) note = "apt: ${status.aptError}"
                            break
                        }
                        if (!status.running && !seenRunning && now - startedAt > NEVER_STARTED_MS) {
                            return fail("The update did not start on the device.")
                        }
                        val step = UpdateStep.entries.firstOrNull { it.key == status.step }
                        if (step != null) {
                            val key = "${status.step}/${status.phase}"
                            if (key != phaseKey) { phaseKey = key; phaseSince = now }
                            val finishedSteps = deviceSteps.filter { it.ordinal < step.ordinal }
                            publish(steps, step, status.phase, now - phaseSince, finishedSteps)
                        }
                    }
                }
            }
            done += deviceSteps
        }

        if (UpdateStep.App in steps) {
            publish(steps, UpdateStep.App, "checking", 0, done)
            val outcome = updateApp()
            if (outcome.failure != null) return fail(outcome.failure)
            note = listOfNotNull(note, outcome.note).joinToString("\n").ifBlank { null }
            done += UpdateStep.App
        }
        state = state?.copy(finished = true, progress = 1f, completed = done, label = "Update finished", note = note, minimized = false)
    }

    private class AppOutcome(val failure: String? = null, val note: String? = null)

    private suspend fun updateApp(): AppOutcome {
        // Debug builds carry another applicationId and signing key, so they can't take the release APK.
        if (BuildConfig.DEBUG) return AppOutcome(note = "App: skipped in a debug build.")
        val available = fetchDeviceAppVersion(device.host, device.port)
            ?: return AppOutcome(failure = "Could not read the app version from the device.")
        if (available.versionCode <= BuildConfig.VERSION_CODE) return AppOutcome(note = "App is already up to date.")
        if (!appContext.packageManager.canRequestPackageInstalls()) {
            appContext.startActivity(
                Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${appContext.packageName}"))
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
            )
            return AppOutcome(failure = "Allow installs from this app, then run the app update again.")
        }
        state = state?.copy(label = phaseLabel(UpdateStep.App, "downloading"))
        downloadAndInstall(appContext, "http://${device.host}:${device.port}/app/latest.apk")
        return AppOutcome(note = "App ${available.versionName} is downloading; confirm the installer when it appears.")
    }
}
