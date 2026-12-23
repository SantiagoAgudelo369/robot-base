# robot-base

La base que uso para los robots que corren solos y le escriben a gente de verdad. Un archivo de Python, sin dependencias.

Un robot que manda recordatorios falla de formas que un script normal no tiene: el reloj lo dispara dos veces, se cae después de enviar y antes de anotarlo, arranca a las tres de la mañana, o alguien lo prende sin haber visto qué iba a mandar. Lo que hay aquí salió de corregir esas fallas en robots que ya estaban trabajando.

```python
from robot_base import Robot, NoSalio

rb = Robot("recordatorios", carpeta="./recordatorios")
with rb.corrida():
    if rb.en_horario():
        for cita in pendientes():
            rb.efecto("recordatorio:%s" % cita["id"], lambda c=cita: enviar(c), detalle=cita["hora"])
```

## Qué garantiza

| situación | qué hace |
|---|---|
| falta `politica.json` o está mal escrito | corre en ensayo: anota lo que mandaría y no manda nada |
| el mismo recordatorio se pide dos veces | sale uno |
| el proceso muere mientras envía | queda marcado `enviando` y no se repite solo; una persona decide |
| se sabe que nada salió (conexión rechazada) | lanza `NoSalio` y se intenta en la siguiente corrida |
| la corrida anterior sigue andando | la nueva se retira |
| se llega al tope del día o de llamadas a la IA | para y deja el resto para mañana |
| el robot dejó de correr | `latido.json` tiene la hora de la última corrida para que otro proceso lo note |

## La política

Vive en un archivo aparte para poder apagar el robot sin tocar código:

```json
{
  "modo": "activo",
  "horario": {"dias": [0, 1, 2, 3, 4, 5], "desde": "08:00", "hasta": "18:00"},
  "tope_por_corrida": 20,
  "tope_por_dia": 100,
  "llm_tope_dia": 0
}
```

`modo` puede ser `apagado`, `ensayo` o `activo`. La zona horaria sale de la variable `ROBOT_ZONA` (por defecto, `America/Bogota`).

## Límites

Usa `flock`, así que corre en Linux y macOS. La marca de `a lo sumo una vez` vale para un solo equipo; para dos equipos con el mismo trabajo está [turno-entre-equipos](https://github.com/SantiagoAgudelo369/turno-entre-equipos).

## Pruebas

```bash
python3 -m unittest discover -s tests
```

Python 3.11 o más nuevo, sin instalar nada.

Lo escribo con Claude Code: yo defino qué tiene que pasar, lo pruebo y respondo por lo que publico. Licencia MIT.

*English: a single-file, stdlib-only base for unattended bots that message real people: dry-run by default, at-most-once side effects, business hours, daily caps, LLM quota, locking and heartbeat.*
