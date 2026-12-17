import logging
from datetime import datetime, timedelta, timezone
from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS


def get_bucket_from_sensor(prefix, sensor) -> str:
    return f"{prefix}_{sensor}"


def write_to_influx(client, influx_org, bucket, measurement_name, tags, fields):
    write_api = client.write_api(write_options=SYNCHRONOUS)
    point = Point(measurement_name).time(datetime.now(timezone.utc), WritePrecision.MS)
    for tag, value in tags.items():
        point = point.tag(tag, value)
    for field, value in fields.items():
        point = point.field(field, value)
    if not point._fields:
        logging.warning(f"Failed to write data: No data for Measurement '{measurement_name}'.")
        return
    try:
        write_api.write(bucket=bucket, org=influx_org, record=point)
        logging.debug(f"Wrote data to {bucket}: {point.to_line_protocol()}")
    except Exception as e:
        logging.error(f"Error when writing to InfluxDB: {e}")


def get_latest_reading(client, org, bucket, fields, lookback="-1h"):
    """
    Returns the most recent value for each requested field in a bucket.

    Args:
        client: An InfluxDBClient.
        org (str): The InfluxDB organization.
        bucket (str): The bucket to read from.
        fields (list[str]): Field names to fetch (e.g. ["Temperature", "Humidity"]).
        lookback (str): How far back to look for the last point (Flux duration).

    Returns:
        dict: {field_name: {"value": float, "time": iso8601_str}} for fields that
              had a point within the lookback window. Missing/offline fields are
              simply absent from the dict.
    """
    if not fields:
        return {}
    query_api = client.query_api()
    field_filter = " or ".join([f'r._field == "{f}"' for f in fields])
    query = f'''
        from(bucket: "{bucket}")
          |> range(start: {lookback})
          |> filter(fn: (r) => {field_filter})
          |> last()
    '''
    result = {}
    try:
        tables = query_api.query(query, org=org)
        for table in tables:
            for record in table.records:
                t = record.get_time()
                result[record.get_field()] = {
                    "value": record.get_value(),
                    "time": t.isoformat() if t is not None else None,
                }
    except Exception as e:
        logging.error(f"Error reading latest from bucket '{bucket}': {e}")
    return result


def rename_db(client, org, old_bucket_name, new_bucket_name):
    buckets_api = client.buckets_api()
    query_api = client.query_api()
    
    # Create a new bucket
    print(f"Creating new bucket: {new_bucket_name}")
    try:
        buckets_api.create_bucket(bucket_name=new_bucket_name, org=org)
    except Exception as e:
        print(f"Bucket creation failed: {e}")
    
    # Copy data from the old bucket to the new bucket
    # We need to construct a query to select data from the old bucket
    query = f'''
        from(bucket: "{old_bucket_name}") 
            |> range(start: 0)
            |> pivot(rowKey:["_time"], columnKey: ["_field"], valueColumn: "_value")
        '''
    print(f"Querying data from {old_bucket_name}...")
    data = query_api.query_data_frame(query)
    if data is not None and not data.empty:
        print(f"Found {len(data)} records. Writing to new bucket {new_bucket_name}...")
        write_api = client.write_api(write_options=client._write_api_options)
        write_api.write(bucket=new_bucket_name, record=data)
        print("Data successfully migrated.")
    else:
        print("No data found to migrate.")
    
    # Delete the old bucket
    print(f"Deleting old bucket: {old_bucket_name}")
    buckets_api.delete_bucket(old_bucket_name, org=org)


def _flux_time(ts):
    """A UTC timestamp (datetime or pandas Timestamp) as a Flux time literal."""
    if getattr(ts, "tzinfo", None) is None:
        raise ValueError("binned queries need timezone-aware times")
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def binned_flux(bucket, fields, start, stop, every_seconds, fn="mean"):
    """
    The Flux query behind :func:`query_binned`.

    - ``toFloat()`` first, so a boolean (a contact sensor's ``contact``) bins
      like a number: ``mean`` would reject booleans, and 1.0/0.0 is what the
      models want anyway.
    - ``group(columns: ["_field"])`` merges the measurements of one bucket:
      the measurement is the device's display name, so a renamed device has
      two of them, and they must land in the same bins.
    - ``createEmpty: true`` with ``timeSrc: "_stop"``: one row per window,
      null where the window was empty, labelled at its end. The value at
      ``t`` therefore only holds observations from ``[t - every, t)``.
    """
    if fn not in ("mean", "last"):
        raise ValueError(f"fn must be mean or last, not {fn!r}")
    field_filter = " or ".join(f'r._field == "{f}"' for f in fields)
    return (
        f'from(bucket: "{bucket}")\n'
        f'  |> range(start: {_flux_time(start)}, stop: {_flux_time(stop)})\n'
        f'  |> filter(fn: (r) => {field_filter})\n'
        f'  |> toFloat()\n'
        f'  |> group(columns: ["_field"])\n'
        f'  |> sort(columns: ["_time"])\n'
        f'  |> aggregateWindow(every: {int(every_seconds)}s, fn: {fn}, '
        f'createEmpty: true, timeSrc: "_stop")'
    )


def query_binned(client, org, bucket, fields, start, stop, every_seconds, fn="mean"):
    """
    Several fields of one bucket, binned on a regular grid.

    Args:
        start, stop: timezone-aware; both on the ``every_seconds`` grid
            (aggregateWindow aligns its windows to the epoch).
        fn (str): ``"mean"`` or ``"last"``.

    Returns:
        dict: ``{field: [(time, value_or_None), ...]}``, time being the end
        of the window. Fields without any data come back as empty lists. The
        caller (``app.models.source.InfluxSource``) puts this on the grid.

    Raises:
        Whatever the client raises: a model build must fail loudly rather
        than build from a silently empty answer.
    """
    out = {f: [] for f in fields}
    if not fields:
        return out
    query = binned_flux(bucket, fields, start, stop, every_seconds, fn)
    tables = client.query_api().query(query, org=org)
    for table in tables:
        for record in table.records:
            field = record.get_field()
            if field in out:
                out[field].append((record.get_time(), record.get_value()))
    return out


def model_output_flux(bucket, model, field, horizon_tag, shift_seconds, start, stop,
                      every_seconds):
    """
    The Flux query behind :func:`query_model_output`.

    - ``range`` covers the predictions whose (shifted) time falls in
      ``(start, stop]``: the issued view reads ``(start + h, stop + h]`` and
      shifts it back by ``h`` (all time columns, so the windows stay on the
      grid).
    - ``timeShift(-1ns)`` on ``_time`` only: a point stamped ``t`` lands in
      the window ``[t - every, t)``, labelled ``t``.
    - ``group()`` merges the generations: the series as it was produced.
    """
    shift = int(shift_seconds)
    a = start + timedelta(seconds=shift)
    b = stop + timedelta(seconds=shift + 1)    # (start, stop]: the point at stop too
    query = (
        f'from(bucket: "{bucket}")\n'
        f'  |> range(start: {_flux_time(a)}, stop: {_flux_time(b)})\n'
        f'  |> filter(fn: (r) => r._measurement == "{model}" and r.horizon == "{horizon_tag}" '
        f'and r._field == "{field}")\n'
    )
    if shift:
        query += f'  |> timeShift(duration: -{shift}s)\n'
    return (query +
            f'  |> timeShift(duration: -1ns, columns: ["_time"])\n'
            f'  |> group()\n'
            f'  |> sort(columns: ["_time"])\n'
            f'  |> aggregateWindow(every: {int(every_seconds)}s, fn: last, '
            f'createEmpty: true, timeSrc: "_stop")')


def model_generations_flux(bucket, model, field, horizon_tag, shift_seconds, start, stop):
    shift = int(shift_seconds)
    a = start + timedelta(seconds=shift)
    b = stop + timedelta(seconds=shift + 1)    # (start, stop]: the point at stop too
    return (
        f'from(bucket: "{bucket}")\n'
        f'  |> range(start: {_flux_time(a)}, stop: {_flux_time(b)})\n'
        f'  |> filter(fn: (r) => r._measurement == "{model}" and r.horizon == "{horizon_tag}" '
        f'and r._field == "{field}")\n'
        f'  |> keep(columns: ["generation"])\n'
        f'  |> group()\n'
        f'  |> distinct(column: "generation")')


def query_model_output(client, org, bucket, model, field, horizon_tag, shift_seconds,
                       start, stop, every_seconds):
    """
    One model output binned on the grid, and the generations present.

    Returns:
        tuple: ``([(time, value_or_None), ...], {generation, ...})``. A
        missing bucket (no model has run yet) is no data, not an error.
    """
    from influxdb_client.rest import ApiException
    try:
        tables = client.query_api().query(
            model_output_flux(bucket, model, field, horizon_tag, shift_seconds, start, stop,
                              every_seconds), org=org)
        gen_tables = client.query_api().query(
            model_generations_flux(bucket, model, field, horizon_tag, shift_seconds,
                                   start, stop), org=org)
    except ApiException as e:
        if getattr(e, "status", None) == 404:
            return [], set()
        raise
    points = [(r.get_time(), r.get_value()) for t in tables for r in t.records]
    generations = set()
    for t in gen_tables:
        for r in t.records:
            try:
                generations.add(int(r.get_value()))
            except (TypeError, ValueError):
                pass
    return points, generations


def delete_measurement(client, org, bucket, measurement):
    """
    Delete every point of one measurement, over all time (a deleted model's
    predictions in the shared ``<prefix>_models`` bucket). A missing bucket
    has nothing to delete.
    """
    from influxdb_client.rest import ApiException
    try:
        client.delete_api().delete("1970-01-01T00:00:00Z", "2262-04-11T00:00:00Z",
                                   f'_measurement="{measurement}"', bucket=bucket, org=org)
    except ApiException as e:
        if getattr(e, "status", None) == 404:
            return False
        raise
    return True


def ensure_bucket(client, org, bucket):
    """Create ``bucket`` if it does not exist yet (``<prefix>_models`` on the
    first prediction). Returns True when it was created."""
    api = client.buckets_api()
    if api.find_bucket_by_name(bucket) is not None:
        return False
    api.create_bucket(bucket_name=bucket, org=org)
    logging.info(f"Created bucket {bucket}")
    return True


def write_points(client, org, bucket, points):
    """
    One batch write (a model tick's predictions).

    Args:
        points: ``[{"measurement", "tags": {}, "time": tz-aware, "fields": {}}]``.

    Raises:
        Whatever the client raises: the caller records it as the run's error.
    """
    records = []
    for p in points:
        point = Point(p["measurement"]).time(p["time"].to_pydatetime()
                                             if hasattr(p["time"], "to_pydatetime")
                                             else p["time"], WritePrecision.S)
        for tag, value in (p.get("tags") or {}).items():
            point = point.tag(tag, str(value))
        for field, value in p["fields"].items():
            point = point.field(field, value)
        records.append(point)
    if records:
        client.write_api(write_options=SYNCHRONOUS).write(bucket=bucket, org=org, record=records)
    return len(records)
