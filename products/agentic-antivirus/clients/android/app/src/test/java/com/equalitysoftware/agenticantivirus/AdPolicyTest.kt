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

    @Test fun shippedConfigContainsOnlyAavAndEightExplicitUnits() {
        val cfg = AdsConfigParser.parse(shipped)
        assertEquals(listOf("ca-app-pub-2980680946304710~7542745688"), cfg.appIds)
        assertEquals(8, cfg.units.size)
        assertEquals(true, cfg.enabled)
        val expected = mapOf(
            Placement.DASHBOARD_BANNER to "5875934086",
            Placement.DEVICE_LIST_BANNER to "9623607407",
            Placement.INCIDENT_LIST_BANNER to "6501126754",
            Placement.SETTINGS_BANNER to "8281112280",
            Placement.HELP_BANNER to "6309555064",
            Placement.SESSION_END_INTERSTITIAL to "1715703938",
            Placement.LIST_NATIVE to "2370310050",
            Placement.APP_OPEN to "9211050578"
        )
        val release = AdUnitRegistry(cfg, debug = false)
        val debugReg = AdUnitRegistry(cfg, debug = true)
        Placement.entries.forEach {
            assertEquals("ca-app-pub-2980680946304710/" + expected.getValue(it), release.unitFor(it))
            assertEquals(TestUnits.forFormat(it.format), debugReg.unitFor(it))
        }
    }

    @Test fun disabledMissingOrDisallowedConfigNeverServesReleaseAds() {
        val cfg = AdsConfigParser.parse(shipped)
        val disabled = AdUnitRegistry(cfg.copy(enabled = false), debug = false)
        val missing = AdUnitRegistry(null, debug = false)
        val disallowed = AdUnitRegistry(cfg.copy(allowed = emptySet()), debug = false)
        Placement.entries.forEach {
            assertNull(disabled.unitFor(it))
            assertNull(missing.unitFor(it))
            assertNull(disallowed.unitFor(it))
        }
    }

    @Test fun wrongPublisherOrFormatFailsClosed() {
        assertThrows(IllegalArgumentException::class.java) {
            AdsConfigParser.parse(shipped.replace("ca-app-pub-2980680946304710/9211050578", "ca-app-pub-1111111111111111/9211050578"))
        }
        assertThrows(IllegalArgumentException::class.java) {
            AdsConfigParser.parse(shipped.replace("\"format\": \"interstitial\"", "\"format\": \"banner\""))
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
