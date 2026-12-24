extern int backend_value(void);

int proxy_value(void)
{
    return backend_value();
}
