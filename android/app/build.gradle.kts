import java.util.Properties

plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.android)
    alias(libs.plugins.kotlin.compose)
    alias(libs.plugins.kotlin.serialization)
}

/**
 * Release signing. The key never lives in this (public) repository: it is read from a
 * properties file outside the repo (default ~/.trading-ai/android-signing.properties,
 * override with TAI_SIGNING_PROPERTIES) or from TAI_SIGNING_* environment variables.
 * scripts/android-release.sh creates the key and the file. Without them a release build
 * stops with a message instead of producing an unsigned or debug-signed APK.
 */
val releaseSigning: Map<String, String>? = run {
    val file = File(
        System.getenv("TAI_SIGNING_PROPERTIES")
            ?: "${System.getProperty("user.home")}/.trading-ai/android-signing.properties",
    )
    val props = Properties()
    if (file.isFile) file.inputStream().use(props::load)
    fun value(key: String, env: String) = System.getenv(env)?.takeIf { it.isNotBlank() } ?: props.getProperty(key)
    val values = mapOf(
        "storeFile" to value("storeFile", "TAI_SIGNING_STORE_FILE"),
        "storePassword" to value("storePassword", "TAI_SIGNING_STORE_PASSWORD"),
        "keyAlias" to value("keyAlias", "TAI_SIGNING_KEY_ALIAS"),
        "keyPassword" to value("keyPassword", "TAI_SIGNING_KEY_PASSWORD"),
    )
    if (values.values.any { it.isNullOrBlank() }) return@run null
    val store = File(values.getValue("storeFile")!!).canonicalFile
    check(!store.path.startsWith(rootDir.parentFile.canonicalPath + File.separator)) {
        "The release keystore must live outside the repository (found $store)."
    }
    @Suppress("UNCHECKED_CAST")
    (values + ("storeFile" to store.path)) as Map<String, String>
}

android {
    namespace = "com.devalfie.tradingai"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.devalfie.tradingai"
        minSdk = 30 // Android 11+: needed for BIOMETRIC_STRONG or DEVICE_CREDENTIAL in one prompt
        targetSdk = 36
        versionCode = 19
        versionName = "1.4.3"
    }

    signingConfigs {
        releaseSigning?.let { cfg ->
            create("release") {
                storeFile = File(cfg.getValue("storeFile"))
                storePassword = cfg.getValue("storePassword")
                keyAlias = cfg.getValue("keyAlias")
                keyPassword = cfg.getValue("keyPassword")
                enableV1Signing = false // minSdk 30: v2/v3 only
                enableV2Signing = true
                enableV3Signing = true
            }
        }
    }

    buildTypes {
        release {
            signingConfig = signingConfigs.findByName("release")
            isMinifyEnabled = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    buildFeatures {
        compose = true
        buildConfig = true
    }
    testOptions {
        unitTests.isIncludeAndroidResources = true // Robolectric UI tests
        unitTests.all { it.maxHeapSize = "2g" }
    }
}

// Refuse to produce a release APK that isn't signed with the release key.
tasks.matching { it.name == "assembleRelease" || it.name == "bundleRelease" }.configureEach {
    doFirst {
        if (releaseSigning == null) {
            throw GradleException(
                "No release signing key. Run scripts/android-release.sh --init once, or set TAI_SIGNING_* " +
                    "variables. The key must stay outside the repository.",
            )
        }
    }
}

kotlin {
    // Target Java 17 bytecode without requiring a JDK 17 install (builds fine on JDK 17 or 21).
    compilerOptions {
        jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17)
    }
}

dependencies {
    implementation(platform(libs.compose.bom))
    implementation(libs.compose.ui)
    implementation(libs.compose.ui.tooling.preview)
    implementation(libs.compose.material3)
    implementation(libs.activity.compose)
    implementation(libs.lifecycle.viewmodel.compose)
    implementation(libs.lifecycle.runtime.compose)
    implementation(libs.biometric)
    implementation(libs.fragment.ktx)
    implementation(libs.okhttp)
    implementation(libs.serialization.json)
    implementation(libs.coroutines.android)
    implementation(libs.work.runtime)
    implementation(libs.glance.appwidget)
    implementation(libs.unifiedpush.connector)
    debugImplementation(libs.compose.ui.tooling)

    testImplementation(libs.junit)
    testImplementation(libs.robolectric)
    testImplementation(platform(libs.compose.bom))
    testImplementation(libs.compose.ui.test.junit4)
    testImplementation(libs.androidx.test.core)
    debugImplementation(libs.compose.ui.test.manifest)
}
