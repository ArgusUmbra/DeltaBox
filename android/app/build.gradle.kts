plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// the pinned, unmodified third-party checkouts (THIRD_PARTY.md); they are local, not vendored
val repoRoot = rootProject.projectDir.parentFile
val rtlsdrSrc = File(repoRoot, "third_party/osmocom-rtl-sdr").absolutePath.replace('\\', '/')
val libusbSrc = File(repoRoot, "drivers/_src/libusb-1.0.30-git/libusb").absolutePath.replace('\\', '/')

android {
    namespace = "org.deltabox.android"
    compileSdk = 35
    ndkVersion = "27.3.13750724"

    defaultConfig {
        applicationId = "org.deltabox.android"
        minSdk = 29
        targetSdk = 35
        versionCode = 39
        versionName = "0.12.9-p4f4a"
        testInstrumentationRunner = "org.deltabox.android.ui.CircleCheck"
        ndk { abiFilters += listOf("arm64-v8a") }
        externalNativeBuild {
            cmake { arguments += listOf("-DDBX_RTLSDR_SRC=$rtlsdrSrc", "-DDBX_LIBUSB_SRC=$libusbSrc") }
        }
    }

    buildFeatures {
        buildConfig = true
    }

    buildTypes {
        release { isMinifyEnabled = false }
    }

    externalNativeBuild {
        cmake {
            path = file("src/main/cpp/CMakeLists.txt")
            version = "3.22.1"
            System.getenv("DELTABOX_ANDROID_BUILD")?.let { buildStagingDirectory = file("$it/cxx") }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }

    testOptions {
        unitTests.isReturnDefaultValues = false
        // optional: copy the simulated session fixture out for the Windows-side verifier cross-check
        unitTests.all { t ->
            System.getenv("DELTABOX_FIXTURE_OUT")?.let { t.systemProperty("dbx.fixtureOut", it) }
            // 010N: DELTABOX_TEST_XINT=1 runs the unit tests interpreted, like the device build (dalvik.vm.usejit=false)
            if (System.getenv("DELTABOX_TEST_XINT") != null) { t.jvmArgs("-Xint"); t.systemProperty("dbx.xint", "1") }
            // M2.1: a desktop JNI build of the native DSP (native-test/build_host_dsp_jni.sh) for Kotlin <-> native
            // equivalence, and an output folder for the DSP reference fixture used by native-test/dsp_check
            System.getenv("DELTABOX_HOST_DSP_LIB")?.let { t.systemProperty("dbx.hostDspLib", it) }
            System.getenv("DELTABOX_DSP_FIXTURE_OUT")?.let { t.systemProperty("dbx.dspFixtureOut", it) }
            // 010S: where the baseline re-qualification run writes the proposed registry (nothing is written without it)
            System.getenv("DELTABOX_RECOVERY_OUT")?.let { t.systemProperty("dbx.recoveryOut", it) }
            // Phase 4F.3: export simulated M4-BES2 fixtures for independent Python verifier cross-check
            System.getenv("DELTABOX_BES2_FIXTURE_OUT")?.let { t.systemProperty("dbx.bes2FixtureOut", it) }
            // Phase 4F.3 (0.12.4-p4f3): replay real sealed hardware sessions for bit-exact streaming parity
            System.getenv("DELTABOX_REPLAY_SESSIONS")?.let { t.systemProperty("dbx.replaySessions", it) }
            System.getenv("DELTABOX_DERIVED_R1_OUT")?.let { t.systemProperty("dbx.derivedR1Out", it) }
        }
    }
    packaging { jniLibs { useLegacyPackaging = false } }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("com.google.android.material:material:1.12.0")
    testImplementation("junit:junit:4.13.2")
}
