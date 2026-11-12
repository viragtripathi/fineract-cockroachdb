# Apache Fineract from the official binary release.
#
# Apache publishes release images on Docker Hub only up to 1.12.1; newer releases ship as a signed
# binary archive. This image is that archive's fineract-provider jar, unchanged, on the same Java
# runtime and with the same settings upstream's own image build uses (see `jib` in
# fineract-provider/build.gradle). Nothing is compiled or patched here.
FROM azul/zulu-openjdk-alpine:25-jre-headless

ARG FINERACT_VERSION=1.16.1
# from https://downloads.apache.org/fineract/1.16.1/apache-fineract-bin-1.16.1.tar.gz.sha512
ARG FINERACT_SHA512=85fdb4b156520e5d13b74fc6f9c69873177e0ded02c9e5781bba627aa434997822bbd114a8224d4c50d948aa12ea12cf216230bbc1ab0472668969597109eb6d

RUN set -eux; \
    cd /tmp; \
    archive="apache-fineract-bin-${FINERACT_VERSION}.tar.gz"; \
    wget -q "https://dlcdn.apache.org/fineract/${FINERACT_VERSION}/${archive}" \
      || wget -q "https://archive.apache.org/dist/fineract/${FINERACT_VERSION}/${archive}"; \
    echo "${FINERACT_SHA512}  ${archive}" | sha512sum -c -; \
    tar -xzf "${archive}" "apache-fineract-bin-${FINERACT_VERSION}/fineract-provider-${FINERACT_VERSION}.jar"; \
    mkdir -p /app/plugins; \
    mv "apache-fineract-bin-${FINERACT_VERSION}/fineract-provider-${FINERACT_VERSION}.jar" /app/fineract-provider.jar; \
    rm -rf "${archive}" "apache-fineract-bin-${FINERACT_VERSION}"

USER nobody:nogroup
EXPOSE 8443
ENTRYPOINT ["java", "-Duser.home=/tmp", "-Dfile.encoding=UTF-8", "-Duser.timezone=UTC", "-Djava.security.egd=file:/dev/./urandom", "-Dloader.path=/app/plugins/", "-jar", "/app/fineract-provider.jar"]
