// The reference for shared/imager_cloudinit.py: Raspberry Pi Imager's own
// CustomisationGenerator, compiled from the rpi-imager commit that
// shared/pins.json pins (pi-forge#111). shared/imager_reference.py writes the
// cases, runs this and compares what it writes with pi-forge's port.
//
//     imager-oracle CASES.json OUTPUT-DIRECTORY
//
// CASES.json:
//
//     {"cases": [{"name": "...", "init_format": "cloudinit-rpi" or "cloudinit",
//                 "settings": {Imager's customizationSettings keys}}],
//      "hashes": [{"name": "...", "password": "...", "release_date": "yyyy-MM-dd"}]}
//
// For each case it writes OUTPUT-DIRECTORY/cases/NAME/user-data and
// network-config, each only when Imager writes it, as
// ImageWriter::_applyCloudInitCustomisationFromSettings and
// DownloadThread::_customizeImage do: user-data with the "#cloud-config"
// line that _customizeImage puts in front of it. cmdline-append holds what
// _applyCloudInitCustomisationFromSettings has _customizeImage append to
// cmdline.txt for the Wi-Fi country, when it appends anything. For each
// hash it writes
// cryptPassword's hash, and whether osUsesYescrypt, to
// OUTPUT-DIRECTORY/hashes.json.
//
// A setting's value is a string or a boolean, as Imager's wizard stores it.
// The password of a case goes in already hashed, as sshUserPassword, so the
// files are the same on every run; sshUserPasswordPlain, which the generator
// would hash with a random salt, is refused.

#include "customization_generator.h"

#include <QByteArray>
#include <QDir>
#include <QFile>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QJsonValue>
#include <QRegularExpression>
#include <QSet>
#include <QString>
#include <QVariantMap>

#include <cstdio>

namespace {

using rpi_imager::CustomisationGenerator;

// getCurrentUser() of ImageWriter: the generator names this user only for
// SSH without a user name, which pi-forge's port refuses. A fixed name keeps
// the output the same on every machine.
const QString CURRENT_USER = QStringLiteral("imager-current-user");

struct Failure {
    QString message;
};

[[noreturn]] void fail(const QString& message)
{
    throw Failure{message};
}

QString stringField(const QJsonObject& object, const QString& key, const QString& where)
{
    const QJsonValue value = object.value(key);
    if (!value.isString())
        fail(where + QStringLiteral(": ") + key + QStringLiteral(" must be a string"));
    return value.toString();
}

// A case's name is a directory name: letters, digits, '.', '_' and '-'.
QString caseName(const QJsonObject& object, const QString& where, QSet<QString>& seen)
{
    static const QRegularExpression valid(QStringLiteral("^[A-Za-z0-9][A-Za-z0-9._-]*$"));
    const QString name = stringField(object, QStringLiteral("name"), where);
    if (!valid.match(name).hasMatch())
        fail(where + QStringLiteral(": the name must be letters, digits, '.', '_' and '-'"));
    if (seen.contains(name))
        fail(where + QStringLiteral(": the name ") + name + QStringLiteral(" is used twice"));
    seen.insert(name);
    return name;
}

QVariantMap settingsOf(const QJsonObject& object, const QString& where)
{
    const QJsonValue value = object.value(QStringLiteral("settings"));
    if (!value.isObject())
        fail(where + QStringLiteral(": settings must be an object"));
    const QJsonObject settings = value.toObject();
    QVariantMap map;
    for (auto it = settings.begin(); it != settings.end(); ++it) {
        if (it.key() == QStringLiteral("sshUserPasswordPlain"))
            fail(where + QStringLiteral(": sshUserPasswordPlain is hashed with a random salt; give sshUserPassword"));
        if (it.value().isString())
            map.insert(it.key(), it.value().toString());
        else if (it.value().isBool())
            map.insert(it.key(), it.value().toBool());
        else
            fail(where + QStringLiteral(": ") + it.key() + QStringLiteral(" must be a string or a boolean"));
    }
    return map;
}

void writeFile(const QString& path, const QByteArray& contents)
{
    QFile file(path);
    if (!file.open(QIODevice::WriteOnly | QIODevice::Truncate) || file.write(contents) != contents.size())
        fail(QStringLiteral("cannot write ") + path);
}

void writeCase(const QJsonObject& object, const QString& where, const QDir& casesDir, QSet<QString>& seen)
{
    const QString name = caseName(object, where, seen);
    const QString initFormat = stringField(object, QStringLiteral("init_format"), where);
    if (initFormat != QStringLiteral("cloudinit") && initFormat != QStringLiteral("cloudinit-rpi"))
        fail(where + QStringLiteral(": init_format must be cloudinit or cloudinit-rpi"));
    const QVariantMap settings = settingsOf(object, where);

    // As ImageWriter::_applyCloudInitCustomisationFromSettings calls it:
    // imageSupportsCcRpi() is true for cloudinit-rpi alone.
    const bool hasCcRpi = initFormat == QStringLiteral("cloudinit-rpi");
    const bool sshEnabled = settings.value(QStringLiteral("sshEnabled")).toBool();
    QByteArray userData = CustomisationGenerator::generateCloudInitUserData(
        settings, QString(), hasCcRpi, sshEnabled, CURRENT_USER);
    const QByteArray networkConfig = CustomisationGenerator::generateCloudInitNetworkConfig(settings, hasCcRpi);

    if (!casesDir.mkpath(name))
        fail(QStringLiteral("cannot create ") + casesDir.filePath(name));
    const QDir dir(casesDir.filePath(name));
    // DownloadThread::_customizeImage writes them only when there is
    // something to write, user-data with the "#cloud-config" line.
    if (!userData.isEmpty())
        writeFile(dir.filePath(QStringLiteral("user-data")), QByteArray("#cloud-config\n") + userData);
    if (!networkConfig.isEmpty())
        writeFile(dir.filePath(QStringLiteral("network-config")), networkConfig);

    // As _applyCloudInitCustomisationFromSettings builds cmdlineAppend: only
    // when there is something to customise, and for a Wi-Fi country that
    // sanitisedCountryCode keeps.
    if (!userData.isEmpty() || !networkConfig.isEmpty()) {
        const QString wifiCountry = settings.value(QStringLiteral("recommendedWifiCountry")).toString().trimmed();
        const QString regdom = CustomisationGenerator::sanitisedCountryCode(wifiCountry);
        if (!wifiCountry.isEmpty() && !regdom.isEmpty())
            writeFile(dir.filePath(QStringLiteral("cmdline-append")),
                      QByteArray(" ") + QByteArray("cfg80211.ieee80211_regdom=") + regdom.toUtf8());
    }
}

QJsonObject hashOf(const QJsonObject& object, const QString& where)
{
    const QString password = stringField(object, QStringLiteral("password"), where);
    const QString releaseDate = stringField(object, QStringLiteral("release_date"), where);
    // As ImageWriter::hashUserPassword does, for the OS's release date.
    const QString hash = CustomisationGenerator::cryptPassword(password.toUtf8(), releaseDate);
    if (hash.isEmpty())
        fail(where + QStringLiteral(": cryptPassword returned no hash"));
    QJsonObject result;
    result.insert(QStringLiteral("hash"), hash);
    result.insert(QStringLiteral("yescrypt"), CustomisationGenerator::osUsesYescrypt(releaseDate));
    return result;
}

QJsonArray arrayOf(const QJsonObject& root, const QString& key)
{
    const QJsonValue value = root.value(key);
    if (!value.isArray())
        fail(key + QStringLiteral(" must be a list"));
    return value.toArray();
}

QJsonObject objectAt(const QJsonArray& array, qsizetype index, const QString& where)
{
    if (!array.at(index).isObject())
        fail(where + QStringLiteral(" must be an object"));
    return array.at(index).toObject();
}

void run(const QString& casesPath, const QString& outputPath)
{
    QFile input(casesPath);
    if (!input.open(QIODevice::ReadOnly))
        fail(QStringLiteral("cannot read ") + casesPath);
    QJsonParseError error;
    const QJsonDocument document = QJsonDocument::fromJson(input.readAll(), &error);
    if (error.error != QJsonParseError::NoError)
        fail(casesPath + QStringLiteral(": ") + error.errorString());
    if (!document.isObject())
        fail(casesPath + QStringLiteral(": must be an object"));
    const QJsonObject root = document.object();
    const QJsonArray cases = arrayOf(root, QStringLiteral("cases"));
    const QJsonArray hashes = arrayOf(root, QStringLiteral("hashes"));

    const QDir output(outputPath);
    if (!output.mkpath(QStringLiteral("cases")))
        fail(QStringLiteral("cannot create ") + output.filePath(QStringLiteral("cases")));
    const QDir casesDir(output.filePath(QStringLiteral("cases")));
    if (!casesDir.isEmpty())
        fail(casesDir.path() + QStringLiteral(" must be empty"));

    QSet<QString> caseNames;
    for (qsizetype i = 0; i < cases.size(); ++i) {
        const QString where = QStringLiteral("cases[%1]").arg(i);
        writeCase(objectAt(cases, i, where), where, casesDir, caseNames);
    }

    QSet<QString> hashNames;
    QJsonObject hashResults;
    for (qsizetype i = 0; i < hashes.size(); ++i) {
        const QString where = QStringLiteral("hashes[%1]").arg(i);
        const QJsonObject object = objectAt(hashes, i, where);
        const QString name = caseName(object, where, hashNames);
        hashResults.insert(name, hashOf(object, where));
    }
    writeFile(output.filePath(QStringLiteral("hashes.json")), QJsonDocument(hashResults).toJson());
}

} // namespace

int main(int argc, char* argv[])
{
    if (argc != 3) {
        std::fprintf(stderr, "usage: %s CASES.json OUTPUT-DIRECTORY\n", argv[0]);
        return 2;
    }
    try {
        run(QString::fromLocal8Bit(argv[1]), QString::fromLocal8Bit(argv[2]));
    } catch (const Failure& failure) {
        std::fprintf(stderr, "imager-oracle: %s\n", failure.message.toUtf8().constData());
        return 1;
    }
    return 0;
}
