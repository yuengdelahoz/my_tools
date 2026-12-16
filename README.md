# my_tools

Este repositorio reúne mis herramientas personales, archivos de configuración y utilidades de escritorio para Linux. Su propósito es mantener en un solo lugar el entorno de trabajo habitual y facilitar su instalación o recuperación en una máquina nueva.

La configuración base de consola y edición se organiza en directorios dedicados: `bash` contiene el perfil y los alias del shell, `vim` agrupa el `vimrc` y sus plugins, `inputrc` ajusta el comportamiento de `readline` y `screenrc` define las preferencias de GNU Screen. El script `run_mytools_setup.sh` automatiza la instalación de dependencias y la creación de los enlaces simbólicos correspondientes en el directorio del usuario mediante las opciones `--install`, `--setup` y `--delete-all`.

Además de la configuración del entorno, el repositorio incluye notas y plantillas prácticas para tareas específicas. En `docker_tools` se guardan ejemplos de `Dockerfile` y comandos frecuentes de Docker; en `android_studio` se encuentra el lanzador de escritorio y notas de configuración; y en `nvidia` se conservan scripts y apuntes para configurar equipos Jetson/NX en modo headless y red local.

Por último, `custom-lock.py` implementa un bloqueo de pantalla propio en Python y GTK3 pensado para ejecutarse bajo `systemd-inhibit` mediante un atajo de teclado en GNOME. Al activarse, apaga los monitores vía DPMS después de un breve retardo, cubre todas las pantallas conectadas con una ventana negra que captura teclado y ratón, y valida la contraseña del usuario contra `/usr/sbin/unix_chkpwd` sin permitir que el equipo entre en suspensión; como respaldo de emergencia, diez clics izquierdos consecutivos en la esquina superior derecha de la pantalla principal cierran el bloqueo.
