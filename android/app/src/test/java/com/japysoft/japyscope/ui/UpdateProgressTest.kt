package com.japysoft.japyscope.ui

import com.japysoft.japyscope.ui.update.UpdateStep
import com.japysoft.japyscope.ui.update.estimateProgress
import com.japysoft.japyscope.ui.update.phaseLabel
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class UpdateProgressTest {
    private val all = listOf(UpdateStep.Apt, UpdateStep.Firmware, UpdateStep.App)

    @Test
    fun progressNeverDecreasesAcrossPhases() {
        val points = listOf(
            estimateProgress(all, UpdateStep.Apt, "apt_checking", 0f),
            estimateProgress(all, UpdateStep.Apt, "apt_upgrading", 0f),
            estimateProgress(all, UpdateStep.Apt, "apt_upgrading", 600f),
            estimateProgress(all, UpdateStep.Firmware, "checking", 0f),
            estimateProgress(all, UpdateStep.Firmware, "downloading", 5f),
            estimateProgress(all, UpdateStep.Firmware, "installing", 1000f),
            estimateProgress(all, UpdateStep.App, "checking", 0f),
        )
        assertEquals(points.sorted(), points)
        assertTrue(points.last() < 1f)
    }

    @Test
    fun aSinglePhaseNeverReachesTheNextOne() {
        val longApt = estimateProgress(all, UpdateStep.Apt, "apt_upgrading", 10_000f)
        val nextStart = estimateProgress(all, UpdateStep.Firmware, "checking", 0f)
        assertTrue(longApt < nextStart)
    }

    @Test
    fun skippedStepsDoNotTakeUpTheBar() {
        val onlyFirmware = listOf(UpdateStep.Firmware)
        assertEquals(0f, estimateProgress(onlyFirmware, UpdateStep.Firmware, "checking", 0f), 0.0001f)
        assertEquals(5f / 45f, estimateProgress(onlyFirmware, UpdateStep.Firmware, "downloading", 0f), 0.0001f)
    }

    @Test
    fun labelsMatchWhatTheDeviceIsDoing() {
        assertEquals("Checking apt", phaseLabel(UpdateStep.Apt, "apt_checking"))
        assertEquals("Updating apt", phaseLabel(UpdateStep.Apt, "apt_upgrading"))
        assertEquals("Checking japyscope-fw", phaseLabel(UpdateStep.Firmware, "checking"))
        assertEquals("Updating japyscope-fw", phaseLabel(UpdateStep.Firmware, "installing"))
        assertEquals("Updating app", phaseLabel(UpdateStep.App, "downloading"))
    }
}
