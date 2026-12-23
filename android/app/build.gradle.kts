import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// Release signing comes from a keystore.properties file outside the repo, written by
// scripts/make-android-keystore.sh (or by CI from secrets). Without it there is no release
// signing config, and the release APK stays unsigned instead of failing the build.
val releaseKeystoreProperties =
    File(System.getProperty("user.home"), ".config/sidetab/keystore.properties")

android {
    namespace = "com.andresmarpz.sidetab"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.andresmarpz.sidetab"
        minSdk = 26
        targetSdk = 35
        versionCode = 2
        versionName = "0.2.0"
    }

    signingConfigs {
        if (releaseKeystoreProperties.isFile) {
            val props = Properties().apply { releaseKeystoreProperties.inputStream().use { load(it) } }
            val required = listOf("storeFile", "storePassword", "keyAlias", "keyPassword")
            val missing = required.filter { props.getProperty(it).isNullOrEmpty() }
            if (missing.isEmpty()) {
                create("release") {
                    storeFile = file(props.getProperty("storeFile"))
                    storePassword = props.getProperty("storePassword")
                    keyAlias = props.getProperty("keyAlias")
                    keyPassword = props.getProperty("keyPassword")
                }
            } else {
                // Debug builds must keep working; the release APK just stays unsigned.
                logger.warn("$releaseKeystoreProperties lacks ${missing.joinToString()}; release APK will be unsigned")
            }
        }
    }

    buildTypes {
        debug {
            isMinifyEnabled = false
            // Debug test APKs must update-install over the release app with the same signing key.
            signingConfigs.findByName("release")?.let { signingConfig = it }
        }
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            signingConfig = signingConfigs.findByName("release")
        }
        // Release code plus the src/debug test hooks, for device tests and latency runs.
        // Never publish it: any app on the tablet can drive the hooks.
        create("bench") {
            initWith(getByName("release"))
            matchingFallbacks += "release"
        }
    }

    sourceSets {
        getByName("bench") {
            java.srcDir("src/debug/java")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    implementation(kotlin("stdlib"))
    implementation("androidx.activity:activity:1.9.3")
    implementation("androidx.camera:camera-core:1.4.1")
    implementation("androidx.camera:camera-camera2:1.4.1")
    implementation("androidx.camera:camera-lifecycle:1.4.1")
    implementation("androidx.camera:camera-view:1.4.1")
    implementation("com.google.zxing:core:3.5.3")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
