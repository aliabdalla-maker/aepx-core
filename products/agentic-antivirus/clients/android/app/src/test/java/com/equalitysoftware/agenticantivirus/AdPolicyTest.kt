package com.equalitysoftware.agenticantivirus

import com.equalitysoftware.agenticantivirus.ads.AdFormat
import com.equalitysoftware.agenticantivirus.ads.AdPacer
import com.equalitysoftware.agenticantivirus.ads.AdUnitRegistry
import com.equalitysoftware.agenticantivirus.ads.AdsConfigParser
import com.equalitysoftware.agenticantivirus.ads.Placement
import com.equalitysoftware.agenticantivirus.ads.RoutePlacement
import com.equalitysoftware.agenticantivirus.ads.TestUnits
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Test
import java.io.File

class AdPolicyTest {
    private val shipped = File("../../../monetization/ads-config.json").readText()

    @Test fun shippedConfigHasBothAppsAndAllFourteenUnitsAndServesNothingInReleaseUntilEnabled() {
        val cfg = AdsConfigParser.parse(shipped)
        assertEquals(listOf("ca-app-pub-2980680946304710~7542745688", "ca-app-pub-2980680946304710~2617421798"), cfg.appIds)
        assertEquals(14, cfg.units.size)
        val release = AdUnitRegistry(cfg, debug = false)
        Placement.entries.forEach { assertNull(release.unitFor(it)) }
    }

    @Test fun configuredUnitsServeTheirPlacementOnceEnabledAndDebugUsesTestIds() {
        val enabledJson = shipped.replace("\"enabled\": false,\n    \"apps\"", "\"enabled\": true,\n    \"apps\"")
        val cfg = AdsConfigParser.parse(enabledJson)
        val release = AdUnitRegistry(cfg, debug = false)
        val debugReg = AdUnitRegistry(cfg, debug = true)
        assertEquals("ca-app-pub-2980680946304710/5875934086", release.unitFor(Placement.DASHBOARD_BANNER))
        assertEquals(TestUnits.forFormat(AdFormat.BANNER), debugReg.unitFor(Placement.DASHBOARD_BANNER))
        assertEquals("ca-app-pub-2980680946304710/1715703938", release.unitFor(Placement.SESSION_END_INTERSTITIAL))
        assertEquals(TestUnits.forFormat(AdFormat.INTERSTITIAL), debugReg.unitFor(Placement.SESSION_END_INTERSTITIAL))
    }

    @Test fun wrongPublisherOrFormatFailsClosed() {
        assertThrows(IllegalArgumentException::class.java) {
            AdsConfigParser.parse(shipped.replace("ca-app-pub-2980680946304710/9211050578", "ca-app-pub-1111111111111111/9211050578"))
        }
        assertThrows(IllegalArgumentException::class.java) {
            AdsConfigParser.parse(shipped.replace(
                "\"id\": \"ca-app-pub-2980680946304710/1715703938\", \"format\": \"interstitial\", \"placement\": \"session_end_interstitial\"",
                "\"id\": \"ca-app-pub-2980680946304710/1715703938\", \"format\": \"banner\", \"placement\": \"session_end_interstitial\""))
        }
    }

    @Test fun pacingIsExactlyFullOrFivePercent() {
        val full = AdPacer(1.0); val paid = AdPacer(0.05)
        assertEquals(1000, (1..1000).count { full.next() })
        assertEquals(50, (1..1000).count { paid.next() })
    }

    @Test fun noAdsOnDecisionOrSensitiveScreens() {
        assertEquals(Placement.DASHBOARD_BANNER, RoutePlacement.forPath("/"))
        listOf("/approvals/", "/incident/?id=1", "/quarantine/", "/login/", "/billing/", "/audit/").forEach {
            assertNull(it, RoutePlacement.forPath(it))
        }
    }
}
